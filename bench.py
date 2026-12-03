"""
Reproducible numbers. Runs the full pipeline on the planted-issue repo in
bench/ (5 planted issues, 2 decoys) in a temp copy with AUTO_APPLY=true, then
judges the result with held-out tests the agent never saw.

    python cli.py bench           # real models from models.yaml
    python cli.py bench --fake    # fake provider, offline fixtures (CI smoke test)

Reports issues detected, issues fixed (held-out tests pass after the fix),
false positives (anything flagged that wasn't planted, decoys included),
speedup per fixed complexity issue (same input, timed in the sandbox before
and after), and p50/p95 latency per pipeline stage from stage_timings.
Needs Neo4j, Postgres and Docker, like the pipeline itself.
"""
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass

import yaml

BENCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench")
REPO_DIR = os.path.join(BENCH_DIR, "repo")
HELDOUT_DIR = os.path.join(BENCH_DIR, "heldout")
MANIFEST = os.path.join(BENCH_DIR, "manifest.yaml")
PROBE = os.path.join(BENCH_DIR, "timing_probe.py")

# bench --fake: MODEL_<AGENT>=fake:fixtures with FAKE_LLM_DIR=bench/ reads bench/fixtures/
FAKE_LLM_DIR = BENCH_DIR
FAKE_SET = "fixtures"
FAKE_AGENTS = ("analyst", "architect", "testgen", "complexity")

TIMING_REPEAT = 3
PLANTED = ("bug", "complexity")


@dataclass(frozen=True)
class Target:
    file: str
    function: str
    kind: str              # bug | complexity | decoy
    heldout: str
    timing_args: str = None


def load_manifest(path: str = MANIFEST) -> list:
    with open(path) as f:
        data = yaml.safe_load(f)
    return [Target(file=t["file"], function=t["function"], kind=t["kind"],
                   heldout=t["heldout"], timing_args=(t.get("timing") or {}).get("args"))
            for t in data["targets"]]


def fake_models() -> dict:
    return {f"MODEL_{agent.upper()}": f"fake:{FAKE_SET}" for agent in FAKE_AGENTS}


# ── scoring (pure, unit-tested) ──────────────────────────────────────────

def score(targets, outcomes, heldout, speed, stages=None, errors=None, tokens=None) -> dict:
    """
    outcomes: {file: {"flagged": [entity], "committed": bool, ...}} per pipeline run
    heldout:  {file: True/False/None} held-out tests after the run
    speed:    {file: {"before_s", "after_s"}} for timed complexity targets
    """
    planted = [t for t in targets if t.kind in PLANTED]
    decoys = [t for t in targets if t.kind == "decoy"]
    known = {(t.file, t.function) for t in planted}

    def flagged(t):
        return t.function in outcomes.get(t.file, {}).get("flagged", [])

    detected = [t for t in planted if flagged(t)]
    fixed = [t for t in detected if outcomes[t.file].get("committed") and heldout.get(t.file)]

    order = [t.file for t in targets] + sorted(set(outcomes) - {t.file for t in targets})
    false_positives = [f"{file}:{fn}" for file in order
                       for fn in outcomes.get(file, {}).get("flagged", [])
                       if (file, fn) not in known]

    timed = {}
    for t in fixed:
        s = speed.get(t.file) or {}
        if t.kind == "complexity" and s.get("before_s") and s.get("after_s"):
            timed[t.function] = {**s, "speedup": s["before_s"] / s["after_s"]}

    return {
        "planted": len(planted),
        "bugs": sum(t.kind == "bug" for t in planted),
        "complexity": sum(t.kind == "complexity" for t in planted),
        "detected": [t.function for t in detected],
        "missed": [t.function for t in planted if t not in detected],
        "fixed": [t.function for t in fixed],
        "false_positives": false_positives,
        "decoys": len(decoys),
        "decoys_flagged": sum(flagged(t) for t in decoys),
        "decoys_broken": [t.function for t in decoys if heldout.get(t.file) is False],
        "speedups": {fn: v["speedup"] for fn, v in timed.items()},
        "timed": timed,
        "stages": stages or {},
        "tokens": tokens or {},
        "errors": list(errors or []),
    }


def _ms(value):
    return "-" if value is None else f"{value:.0f}"


def format_report(r: dict) -> str:
    planted = r["planted"]
    lines = [
        "",
        "=" * 60,
        f"Bench: {planted} planted issues ({r['bugs']} bugs, {r['complexity']} complexity), "
        f"{r['decoys']} decoys",
        "=" * 60,
        f"Detected:         {len(r['detected'])}/{planted}"
        + (f"  ({', '.join(r['detected'])})" if r["detected"] else ""),
        f"Fixed:            {len(r['fixed'])}/{planted}  (held-out tests pass)"
        + (f"  ({', '.join(r['fixed'])})" if r["fixed"] else ""),
        f"False positives:  {len(r['false_positives'])}  "
        f"(decoys flagged {r['decoys_flagged']}/{r['decoys']})"
        + (f"  ({', '.join(r['false_positives'])})" if r["false_positives"] else ""),
    ]
    if r["missed"]:
        lines.append(f"Missed:           {', '.join(r['missed'])}")
    if r["decoys_broken"]:
        lines.append(f"Decoys broken by a fix: {', '.join(r['decoys_broken'])}")
    lines.append("")
    lines.append("Speedup per fixed complexity issue (same input, before vs after):")
    if r["timed"]:
        for fn, t in r["timed"].items():
            lines.append(f"  {fn:<20} {t['speedup']:.1f}x  "
                         f"({t['before_s']:.4f}s -> {t['after_s']:.4f}s)")
    else:
        lines.append("  none")
    lines.append("")
    lines.append("Per-stage latency (ms):")
    lines.append(f"  {'stage':<18} {'n':>3} {'p50':>8} {'p95':>8}")
    for name, s in r["stages"].items():
        lines.append(f"  {name:<18} {s['n']:>3} {_ms(s['p50_ms']):>8} {_ms(s['p95_ms']):>8}")
    tok = r.get("tokens") or {}
    if tok.get("by_model") or tok.get("total"):
        lines.append("")
        lines.append("Tokens (pipeline stages, by model):")
        for model, t in sorted(tok.get("by_model", {}).items()):
            lines.append(f"  {model:<24} in {t['tokens_in']:>7}  out {t['tokens_out']:>6}")
        lines.append(f"  total LLM tokens this process (incl. scan): {tok.get('total', 0)}")
    if r["errors"]:
        lines.append("")
        lines.append("Errors:")
        lines.extend(f"  {e}" for e in r["errors"])
    return "\n".join(lines)


def fake_run_ok(r: dict) -> bool:
    """With the fake fixtures every planted issue is found and fixed, nothing else."""
    return (len(r["detected"]) == r["planted"] and len(r["fixed"]) == r["planted"]
            and not r["false_positives"] and not r["decoys_broken"] and not r["errors"])


def exit_code(r: dict, fake: bool) -> int:
    if r["errors"]:
        return 1
    if fake and not fake_run_ok(r):
        return 1
    return 0


# ── running it (needs Neo4j, Postgres, Docker) ───────────────────────────

@contextmanager
def _env(values: dict):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _time(repo, t, errors):
    """Best-of-N seconds for one call of the target, measured in the sandbox."""
    import sandbox
    package, rel = sandbox.build_package(os.path.join(repo, t.file), PROBE, repo_root=repo)
    out = sandbox.run_command(package, ["python", rel, t.file[:-3], t.function,
                                        t.timing_args, str(TIMING_REPEAT)])
    for line in (out["output"] or "").splitlines():
        if line.startswith("BENCH_TIMING "):
            return json.loads(line[len("BENCH_TIMING "):])["seconds"]
    errors.append(f"{t.file}: timing failed: {out['error'] or (out['output'] or '')[-300:]}")
    return None


def _heldout(repo, t, errors):
    import sandbox
    from validation_agent import run_tests_in_sandbox
    package, rel = sandbox.build_package(
        os.path.join(repo, t.file), os.path.join(HELDOUT_DIR, t.heldout), repo_root=repo)
    result = run_tests_in_sandbox(package, rel)
    if result["output"] is None:
        errors.append(f"{t.file}: held-out tests could not run: {result['error']}")
        return None
    return result["passed"]


def run(fake: bool = False, keep: bool = False) -> dict:
    targets = load_manifest()
    env = {"AUTO_APPLY": "true"}
    if fake:
        env.update(fake_models(), FAKE_LLM_DIR=FAKE_LLM_DIR)

    workdir = tempfile.mkdtemp(prefix="proactive-bench-")
    repo = os.path.join(workdir, "repo")
    shutil.copytree(REPO_DIR, repo)
    errors, outcomes, run_ids, speed, heldout = [], {}, [], {}, {}
    crawled, tokens = False, {}
    import llm
    tokens_before = llm.usage_today()["tokens"]
    with _env(env):
        try:
            import ledger
            import timings
            from agent_state import PipelineState
            from crawler import crawl
            from orchestrator import run_pipeline

            ledger.init_ledger()
            timings.init_store()

            for t in targets:
                if t.kind == "complexity":
                    speed[t.file] = {"before_s": _time(repo, t, errors)}

            crawl(repo, generate_tests=False)  # the pipeline writes its own tests
            crawled = True

            for t in targets:
                try:
                    state = run_pipeline(os.path.join(repo, t.file), triggered_by="bench")
                except Exception as e:
                    errors.append(f"{t.file}: pipeline crashed: {type(e).__name__}: {e}")
                    continue
                if state is None:
                    errors.append(f"{t.file}: pipeline was busy and queued the run")
                    continue
                issue = state.issue_report
                run_ids.append(state.run_id)
                if state.error:
                    errors.append(f"{t.file}: run failed on an LLM error: {state.error}")
                outcomes[t.file] = {
                    "flagged": list(issue.entities_involved) if issue else [],
                    "committed": bool(issue and state.state == PipelineState.DONE),
                    "run_id": state.run_id,
                }

            for t in targets:
                heldout[t.file] = _heldout(repo, t, errors)
                if t.kind == "complexity" and outcomes.get(t.file, {}).get("committed"):
                    speed[t.file]["after_s"] = _time(repo, t, errors)

            stages = timings.stage_stats(run_ids)
            tokens = {"by_model": timings.token_totals(run_ids),
                      "total": llm.usage_today()["tokens"] - tokens_before}
        except Exception as e:
            errors.append(f"bench aborted: {type(e).__name__}: {e}")
            stages = {}
        finally:
            if crawled:
                try:
                    from crawler import clear_graph
                    clear_graph(repo)
                except Exception as e:
                    print(f"  [Bench] could not remove the temp repo from the graph: {e}")
            if keep:
                print(f"  [Bench] kept the fixed copy at {repo}")
            else:
                shutil.rmtree(workdir, ignore_errors=True)

    return score(targets, outcomes, heldout, speed, stages=stages, errors=errors, tokens=tokens)


def main(fake: bool = False, keep: bool = False) -> int:
    report = run(fake=fake, keep=keep)
    print(format_report(report))
    return exit_code(report, fake)
