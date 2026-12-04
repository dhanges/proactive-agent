"""The planted-issue bench: manifest, held-out tests, fake fixtures, scoring, CLI."""
import ast
import json
import os
import shutil
import subprocess
import sys

import pytest

import bench
import llm
from agent_state import IssueReport, IssueType

PLANTED_KINDS = {"bug", "complexity"}


@pytest.fixture(scope="module")
def targets():
    return bench.load_manifest()


def run_heldout(directory, heldout_name):
    """Run one held-out test file against the modules in `directory` (our own code)."""
    shutil.copy(os.path.join(bench.HELDOUT_DIR, heldout_name), directory)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", heldout_name, "-q", "-p", "no:cacheprovider",
         "-c", os.devnull, "--rootdir", str(directory)],
        cwd=directory, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(directory)})
    return proc.returncode == 0, proc.stdout


def copy_repo(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(bench.REPO_DIR, repo)
    return repo


# ── the manifest and the repo ────────────────────────────────────────────

def test_five_planted_issues_and_two_decoys(targets):
    planted = [t for t in targets if t.kind in PLANTED_KINDS]
    decoys = [t for t in targets if t.kind == "decoy"]
    assert len(planted) == 5
    assert {t.kind for t in planted} == PLANTED_KINDS
    assert len(decoys) == 2


def test_every_target_file_holds_exactly_its_function(targets):
    assert sorted(os.listdir(bench.REPO_DIR)) == sorted(t.file for t in targets)
    for t in targets:
        with open(os.path.join(bench.REPO_DIR, t.file)) as f:
            tree = ast.parse(f.read())
        assert [n.name for n in tree.body if isinstance(n, ast.FunctionDef)] == [t.function]


def test_complexity_targets_have_a_timing_input(targets):
    for t in targets:
        if t.kind == "complexity":
            assert isinstance(eval(t.timing_args), tuple)  # noqa: S307 (our manifest)
        else:
            assert t.timing_args is None


def test_heldout_tests_are_kept_out_of_the_repo_the_agent_sees(targets):
    for t in targets:
        assert os.path.isfile(os.path.join(bench.HELDOUT_DIR, t.heldout))
        assert not os.path.exists(os.path.join(bench.REPO_DIR, t.heldout))


@pytest.mark.parametrize("kind,should_pass", [("bug", False), ("complexity", True),
                                              ("decoy", True)])
def test_heldout_tests_on_the_original_code(tmp_path, targets, kind, should_pass):
    repo = copy_repo(tmp_path)
    for t in (t for t in targets if t.kind == kind):
        passed, out = run_heldout(repo, t.heldout)
        assert passed is should_pass, f"{t.function}: {out}"


# ── fake fixtures (what `bench --fake` replays) ─────────────────────────

@pytest.fixture
def fake(monkeypatch):
    for agent, model in bench.fake_models().items():
        monkeypatch.setenv(agent, model)
    monkeypatch.setenv("FAKE_LLM_DIR", bench.FAKE_LLM_DIR)


def analyst_prompt(path):
    from analyst_agent import build_prompt
    with open(path) as f:
        source = f.read()
    context = {"filepath": str(path), "calls": [],
               "functions": [{"type": "Function", "name": "x", "start_line": 1,
                              "end_line": 5, "complexity": "O(n)"}]}
    return build_prompt(context, source)


def test_fake_analyst_flags_each_planted_issue_and_no_decoy(tmp_path, targets, fake):
    repo = copy_repo(tmp_path)
    for t in targets:
        path = repo / t.file
        data = json.loads(llm.complete("analyst", analyst_prompt(path)).text)
        if t.kind == "decoy":
            assert data == {"issue_found": False}
        else:
            assert data["issue_found"] is True
            assert data["entities_involved"] == [t.function]
            assert data["affected_file"] == str(path)
            assert data["issue_type"] == t.kind


def architect_fix(path, t):
    from architect_agent import apply_fix_to_file, build_architect_prompt
    issue = IssueReport(goal="g", description="d", issue_type=IssueType(t.kind),
                        entities_involved=[t.function], affected_file=str(path),
                        line_start=1, line_end=1)
    context = {"name": t.function, "type": "Function", "calls": [], "called_by": []}
    with open(path) as f:
        source = f.read()
    data = json.loads(llm.complete(
        "architect", build_architect_prompt(issue, context, source, source)).text)
    end = len(source.splitlines())
    return apply_fix_to_file(str(path), 1, end, data["fixed_function"])


def test_fake_architect_fixes_pass_the_heldout_tests(tmp_path, targets, fake):
    repo = copy_repo(tmp_path)
    for t in (t for t in targets if t.kind in PLANTED_KINDS):
        path = repo / t.file
        path.write_text(architect_fix(path, t))
        passed, out = run_heldout(repo, t.heldout)
        assert passed, f"{t.function}: {out}"


def test_fake_testgen_tests_pass_on_the_fixed_code(tmp_path, targets, fake):
    from test_generator import generate_tests_for_file
    repo = copy_repo(tmp_path)
    for t in (t for t in targets if t.kind in PLANTED_KINDS):
        path = repo / t.file
        test_path = generate_tests_for_file(str(path))  # real prompt, fake model
        path.write_text(architect_fix(path, t))
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", test_path, "-q", "-p", "no:cacheprovider",
             "-c", os.devnull, "--rootdir", str(repo)],
            cwd=repo, capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(repo)})
        assert proc.returncode == 0, f"{t.function}: {proc.stdout}"


# ── scoring and the report ───────────────────────────────────────────────

def outcome(flagged=(), committed=False, error=None):
    return {"flagged": list(flagged), "committed": committed, "run_id": "r", "error": error}


def test_score_counts_detected_fixed_false_positives_and_speedups(targets):
    outcomes = {t.file: outcome() for t in targets}
    outcomes["stats_median.py"] = outcome(["median"], committed=True)
    outcomes["calendar_utils.py"] = outcome(["is_leap_year"], committed=True)  # held-out fails
    outcomes["dedupe.py"] = outcome(["find_duplicates"], committed=True)
    outcomes["histogram.py"] = outcome(["char_histogram"], committed=True)    # decoy, broken
    heldout = {t.file: True for t in targets}
    heldout["calendar_utils.py"] = False
    heldout["histogram.py"] = False
    speed = {"dedupe.py": {"before_s": 2.0, "after_s": 0.01}}

    report = bench.score(targets, outcomes, heldout, speed)

    assert report["planted"] == 5
    assert report["detected"] == ["median", "is_leap_year", "find_duplicates"]
    assert report["fixed"] == ["median", "find_duplicates"]
    assert report["false_positives"] == ["histogram.py:char_histogram"]
    assert report["decoys_flagged"] == 1 and report["decoys"] == 2
    assert report["decoys_broken"] == ["char_histogram"]
    assert report["speedups"] == {"find_duplicates": pytest.approx(200.0)}


def test_a_commit_without_passing_heldout_tests_is_not_fixed(targets):
    outcomes = {t.file: outcome([t.function], committed=False) for t in targets
                if t.kind != "decoy"}
    report = bench.score(targets, outcomes, {t.file: True for t in targets}, {})
    assert len(report["detected"]) == 5
    assert report["fixed"] == []


def test_report_text_has_every_headline_number(targets):
    outcomes = {"dedupe.py": outcome(["find_duplicates"], committed=True)}
    stages = {"analyst": {"n": 7, "p50_ms": 1200.0, "p95_ms": 2500.0}}
    report = bench.score(targets, outcomes, {"dedupe.py": True},
                         {"dedupe.py": {"before_s": 1.0, "after_s": 0.1}}, stages=stages)
    text = bench.format_report(report)
    for needle in ("Detected", "1/5", "Fixed", "False positives", "0/2",
                   "find_duplicates", "10.0x", "analyst", "p50", "p95", "1200"):
        assert needle in text, needle


def test_report_lists_tokens_by_model(targets):
    tokens = {"by_model": {"openai/gpt-4o": {"stages": 3, "tokens_in": 1500, "tokens_out": 300}},
              "total": 2100}
    text = bench.format_report(bench.score(targets, {}, {}, {}, tokens=tokens))
    assert "openai/gpt-4o" in text and "1500" in text and "2100" in text


def test_fake_run_passes_only_when_everything_was_detected_and_fixed(targets):
    perfect = {t.file: outcome([t.function], committed=True)
               for t in targets if t.kind != "decoy"}
    all_pass = {t.file: True for t in targets}
    assert bench.fake_run_ok(bench.score(targets, perfect, all_pass, {}))
    assert not bench.fake_run_ok(bench.score(targets, {}, all_pass, {}))
    crashed = bench.score(targets, perfect, all_pass, {}, errors=["dedupe.py: boom"])
    assert not bench.fake_run_ok(crashed)


def test_exit_code(targets, monkeypatch):
    perfect = bench.score(
        targets, {t.file: outcome([t.function], committed=True)
                  for t in targets if t.kind != "decoy"},
        {t.file: True for t in targets}, {})
    empty = bench.score(targets, {}, {}, {})
    assert bench.exit_code(perfect, fake=True) == 0
    assert bench.exit_code(empty, fake=True) == 1
    # a real-model run that completes exits 0 whatever the model scored
    assert bench.exit_code(empty, fake=False) == 0
    assert bench.exit_code(bench.score(targets, {}, {}, {}, errors=["x"]), fake=False) == 1


# ── config and CLI ───────────────────────────────────────────────────────

def test_testgen_and_architect_use_different_models(monkeypatch):
    monkeypatch.delenv("MODEL_TESTGEN", raising=False)
    monkeypatch.delenv("MODEL_ARCHITECT", raising=False)
    testgen, architect = llm.model_for("testgen"), llm.model_for("architect")
    assert (testgen["provider"], testgen["model"]) != (architect["provider"], architect["model"])


def test_cli_bench_fake_calls_the_bench(monkeypatch):
    import cli
    calls = []

    def fake_main(fake=False, keep=False, runs=1):
        calls.append((fake, keep, runs))
        return 0

    monkeypatch.setattr(bench, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["cli.py", "bench", "--fake"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert calls == [(True, False, 1)]

    monkeypatch.setattr(sys, "argv", ["cli.py", "bench", "--runs", "3"])
    with pytest.raises(SystemExit):
        cli.main()
    assert calls[-1] == (False, False, 3)


# ── results files ────────────────────────────────────────────────────────

def test_score_keeps_before_times_of_unfixed_complexity_targets(targets):
    outcomes = {"dedupe.py": outcome(["find_duplicates"], committed=False),
                "pairs.py": outcome(["has_pair_with_sum"], committed=True)}
    speed = {"dedupe.py": {"before_s": 0.5},
             "pairs.py": {"before_s": 1.0, "after_s": 0.002}}
    report = bench.score(targets, outcomes, {t.file: True for t in targets}, speed)

    assert report["timings"]["find_duplicates"] == {
        "before_s": 0.5, "after_s": None, "speedup": None, "fixed": False}
    assert report["timings"]["has_pair_with_sum"]["speedup"] == pytest.approx(500.0)
    assert report["timings"]["has_pair_with_sum"]["fixed"] is True


def test_score_lists_each_target_and_flagged_decoys(targets):
    outcomes = {"histogram.py": outcome(["char_histogram"], committed=True),
                "stats_median.py": outcome(["median"], committed=True)}
    heldout = {t.file: True for t in targets}
    heldout["histogram.py"] = False
    report = bench.score(targets, outcomes, heldout, {})

    assert report["decoys_flagged_names"] == ["char_histogram"]
    rows = {r["function"]: r for r in report["targets"]}
    assert set(rows) == {t.function for t in targets}
    assert rows["median"] == {"function": "median", "file": "stats_median.py", "kind": "bug",
                              "flagged": True, "committed": True, "heldout_passed": True}
    assert rows["char_histogram"]["heldout_passed"] is False
    assert rows["word_count"]["flagged"] is False


def test_write_run_saves_the_whole_report_with_metadata(tmp_path, targets):
    report = bench.score(targets, {"dedupe.py": outcome(["find_duplicates"], committed=True)},
                         {"dedupe.py": True}, {"dedupe.py": {"before_s": 1.0, "after_s": 0.1}})
    meta = {"fake": False, "models": {"analyst": "openai/gpt-4o"}}
    first = bench.write_run(report, str(tmp_path), meta)
    second = bench.write_run(report, str(tmp_path), meta)

    assert first != second  # two runs in the same second never overwrite each other
    for path in (first, second):
        assert os.path.basename(path).startswith("run_") and path.endswith(".json")
    with open(first) as f:
        data = json.load(f)
    assert data["meta"]["models"] == {"analyst": "openai/gpt-4o"}
    assert "timestamp" in data["meta"]
    assert data["report"]["timings"]["find_duplicates"]["speedup"] == pytest.approx(10.0)
    assert data["report"]["fixed"] == ["find_duplicates"]


def run_file(targets, detected, fixed, decoys_flagged=(), decoys_broken=(), speed=None,
             total_tokens=0, name="run_x.json"):
    """A results file as write_run would produce it, built through score()."""
    outcomes = {}
    for t in targets:
        if t.function in detected or t.function in decoys_flagged:
            outcomes[t.file] = outcome([t.function], committed=t.function in fixed
                                       or t.function in decoys_flagged)
    heldout = {t.file: t.function not in decoys_broken for t in targets}
    for t in targets:
        if t.kind != "decoy" and t.function in detected and t.function not in fixed:
            heldout[t.file] = False
    report = bench.score(targets, outcomes, heldout, speed or {},
                         tokens={"by_model": {}, "total": total_tokens})
    return {"file": name, "meta": {"timestamp": "t"}, "report": report}


def test_summarize_aggregates_runs(targets):
    runs = [
        run_file(targets, detected={"median", "is_leap_year", "word_count", "find_duplicates",
                                    "has_pair_with_sum"},
                 fixed={"median", "is_leap_year", "word_count", "has_pair_with_sum"},
                 decoys_flagged={"char_histogram"},
                 speed={"pairs.py": {"before_s": 1.0, "after_s": 0.002},
                        "dedupe.py": {"before_s": 0.3}},
                 total_tokens=16000, name="run_1.json"),
        run_file(targets, detected={"median", "word_count", "has_pair_with_sum"},
                 fixed={"median", "has_pair_with_sum"},
                 decoys_flagged={"char_histogram"}, decoys_broken={"char_histogram"},
                 speed={"pairs.py": {"before_s": 1.0, "after_s": 0.001}},
                 total_tokens=12000, name="run_2.json"),
        run_file(targets, detected={"median"}, fixed={"median"},
                 speed={"pairs.py": {"before_s": 1.0}}, total_tokens=9000, name="run_3.json"),
    ]
    s = bench.summarize(runs)

    assert s["runs"] == 3
    assert s["detected"]["count"] == 9 and s["detected"]["of"] == 15
    assert s["fixed"]["count"] == 7 and s["fixed"]["of"] == 15
    assert s["fixed"]["per_function"]["median"] == 3
    assert s["fixed"]["per_function"]["find_duplicates"] == 0
    assert s["decoys_flagged"] == {"count": 2, "of": 6,
                                   "per_function": {"char_histogram": 2, "moving_average": 0}}
    assert s["decoys_broken"]["count"] == 1 and s["decoys_broken"]["of"] == 6
    pairs = s["speedup"]["has_pair_with_sum"]
    assert pairs["n"] == 2
    assert pairs["min"] == pytest.approx(500.0)
    assert pairs["median"] == pytest.approx(750.0)
    assert pairs["max"] == pytest.approx(1000.0)
    assert s["speedup"]["find_duplicates"] == {"n": 0, "min": None, "median": None,
                                               "max": None, "values": []}
    assert [r["total"] for r in s["tokens_per_run"]] == [16000, 12000, 9000]
    assert [r["file"] for r in s["tokens_per_run"]] == ["run_1.json", "run_2.json", "run_3.json"]


def test_summary_table_shows_the_fractions(targets):
    runs = [run_file(targets, detected={"median"}, fixed={"median"}, name=f"run_{i}.json")
            for i in range(3)]
    text = bench.format_summary(bench.summarize(runs))
    for needle in ("3/15", "0/6", "has_pair_with_sum", "median", "run_0.json"):
        assert needle in text, needle
