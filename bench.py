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
RESULTS_DIR = os.path.join(BENCH_DIR, "results")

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

    # every complexity target's times, including the ones that weren't fixed
    timings_by_fn = {}
    for t in (t for t in planted if t.kind == "complexity"):
        s = speed.get(t.file) or {}
        timings_by_fn[t.function] = {
            "before_s": s.get("before_s"),
            "after_s": s.get("after_s") if t.function in timed else None,
            "speedup": timed[t.function]["speedup"] if t.function in timed else None,
            "fixed": t in fixed,
        }

    rows = [{"function": t.function, "file": t.file, "kind": t.kind, "flagged": flagged(t),
             "committed": bool(outcomes.get(t.file, {}).get("committed")),
             "heldout_passed": heldout.get(t.file)}
            for t in targets]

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
        "decoys_flagged_names": [t.function for t in decoys if flagged(t)],
        "decoys_broken": [t.function for t in decoys if heldout.get(t.file) is False],
        "speedups": {fn: v["speedup"] for fn, v in timed.items()},
        "timed": timed,
        "timings": timings_by_fn,
        "targets": rows,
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


# ── results files and the multi-run summary (pure, unit-tested) ──────────

def write_run(report: dict, results_dir: str, meta: dict) -> str:
    """Save one run's full report and metadata as run_<UTC timestamp>.json."""
    from datetime import datetime, timezone
    os.makedirs(results_dir, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(results_dir, f"run_{stamp}.json")
    n = 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(results_dir, f"run_{stamp}_{n}.json")
    with open(path, "w") as f:
        json.dump({"meta": {"timestamp": now.isoformat(), **meta}, "report": report},
                  f, indent=2, sort_keys=True)
        f.write("\n")
    return path


def _spread(values) -> dict:
    import statistics
    values = sorted(values)
    if not values:
        return {"n": 0, "min": None, "median": None, "max": None, "values": []}
    return {"n": len(values), "min": values[0], "median": statistics.median(values),
            "max": values[-1], "values": values}


def summarize(runs: list) -> dict:
    """
    Aggregate run files ({"file", "meta", "report"}) into totals over all runs:
    detected/fixed out of runs x planted, decoys flagged/broken out of
    runs x decoys, speedup per complexity function over the runs that fixed
    it, and tokens per run.
    """
    def count(key, kinds):
        per_fn, total, of = {}, 0, 0
        for run in runs:
            r = run["report"]
            rows = [row for row in r["targets"] if row["kind"] in kinds]
            of += len(rows)
            hits = set(r[key]) if key != "decoys_flagged" else set(r["decoys_flagged_names"])
            for row in rows:
                hit = row["function"] in hits
                per_fn[row["function"]] = per_fn.get(row["function"], 0) + hit
                total += hit
        return {"count": total, "of": of, "per_function": per_fn}

    complexity_fns = []
    for run in runs:
        for fn in run["report"]["timings"]:
            if fn not in complexity_fns:
                complexity_fns.append(fn)
    speedup = {fn: _spread([run["report"]["timings"][fn]["speedup"] for run in runs
                            if run["report"]["timings"].get(fn, {}).get("speedup")])
               for fn in complexity_fns}

    return {
        "runs": len(runs),
        "files": [run["file"] for run in runs],
        "detected": count("detected", PLANTED),
        "fixed": count("fixed", PLANTED),
        "decoys_flagged": count("decoys_flagged", ("decoy",)),
        "decoys_broken": count("decoys_broken", ("decoy",)),
        "false_positives": [{"file": run["file"], "flagged": run["report"]["false_positives"]}
                            for run in runs],
        "speedup": speedup,
        "tokens_per_run": [{"file": run["file"],
                            "total": (run["report"].get("tokens") or {}).get("total"),
                            "by_model": (run["report"].get("tokens") or {}).get("by_model", {})}
                           for run in runs],
        "errors": [{"file": run["file"], "errors": run["report"]["errors"]}
                   for run in runs if run["report"]["errors"]],
    }


def format_summary(s: dict) -> str:
    def frac(c):
        return f"{c['count']}/{c['of']}"

    def num(v):
        return "-" if v is None else f"{v:.1f}x"

    lines = ["", "=" * 60, f"Bench summary over {s['runs']} runs", "=" * 60,
             f"Detected:        {frac(s['detected'])}",
             f"Fixed:           {frac(s['fixed'])}  (held-out tests pass)",
             f"Decoys flagged:  {frac(s['decoys_flagged'])}",
             f"Decoys broken:   {frac(s['decoys_broken'])}",
             "",
             f"  {'function':<20} {'detected':>9} {'fixed':>6}"]
    for fn, n in s["detected"]["per_function"].items():
        lines.append(f"  {fn:<20} {n:>5}/{s['runs']:<3} {s['fixed']['per_function'][fn]:>2}/{s['runs']}")
    for fn, n in s["decoys_flagged"]["per_function"].items():
        lines.append(f"  {fn:<20} flagged {n}/{s['runs']}, broken "
                     f"{s['decoys_broken']['per_function'][fn]}/{s['runs']}  (decoy)")
    lines += ["", "Speedup per complexity function (runs where it was fixed):",
              f"  {'function':<20} {'n':>3} {'min':>9} {'median':>9} {'max':>9}"]
    for fn, sp in s["speedup"].items():
        lines.append(f"  {fn:<20} {sp['n']:>3} {num(sp['min']):>9} {num(sp['median']):>9} "
                     f"{num(sp['max']):>9}")
    lines += ["", "Tokens per run:"]
    for t in s["tokens_per_run"]:
        lines.append(f"  {t['file']:<36} {t['total']}")
    if s["errors"]:
        lines += ["", "Runs with errors:"]
        lines += [f"  {e['file']}: {'; '.join(e['errors'])}" for e in s["errors"]]
    return "\n".join(lines)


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


def run_meta(fake: bool) -> dict:
    """Which code and models produced a run."""
    import subprocess
    import llm
    try:
        commit = subprocess.run(["git", "-C", os.path.dirname(os.path.abspath(__file__)),
                                 "rev-parse", "HEAD"], capture_output=True, text=True,
                                timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        commit = None
    models = {}
    for agent in FAKE_AGENTS:
        cfg = (fake_models().get(f"MODEL_{agent.upper()}", "").split(":", 1)
               if fake else None)
        models[agent] = (f"fake/{cfg[1]}" if cfg else
                         "{provider}/{model}".format(**llm.model_for(agent)))
    return {"fake": fake, "commit": commit, "models": models}


def main(fake: bool = False, keep: bool = False, runs: int = 1,
         results_dir: str = None) -> int:
    """
    Run the bench `runs` times. Real-model runs save each report to
    bench/results/run_<timestamp>.json, and with runs > 1 also summary.json
    over those runs. Fake runs (the CI smoke test) write nothing unless
    results_dir is given.
    """
    if results_dir is None and not fake:
        results_dir = RESULTS_DIR
    loaded, codes = [], []
    for i in range(runs):
        if runs > 1:
            print(f"\n[Bench] run {i + 1}/{runs}")
        report = run(fake=fake, keep=keep)
        print(format_report(report))
        codes.append(exit_code(report, fake))
        if results_dir:
            path = write_run(report, results_dir, run_meta(fake))
            print(f"  [Bench] results: {path}")
            loaded.append({"file": os.path.relpath(path, results_dir),
                           "meta": run_meta(fake), "report": report})
    if results_dir and runs > 1:
        summary = summarize(loaded)
        path = os.path.join(results_dir, "summary.json")
        with open(path, "w") as f:
            json.dump(summary, f, indent=2, sort_keys=True)
            f.write("\n")
        print(format_summary(summary))
        print(f"  [Bench] summary: {path}")
    return max(codes)
