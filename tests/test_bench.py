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

    def fake_main(fake=False, keep=False):
        calls.append((fake, keep))
        return 0

    monkeypatch.setattr(bench, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["cli.py", "bench", "--fake"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert calls == [(True, False)]
