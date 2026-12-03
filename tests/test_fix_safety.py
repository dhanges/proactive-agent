"""
Regression tests for the broken commit seen on sample_repo/utils.py
(2026-12-03): the architect spliced the fix at LLM-supplied line numbers that
covered only part of the function, and the validator passed a fixed file
that failed to import because a collection error looked like "no regressions".
"""
import json
import types

import pytest

import architect_agent
import commit_tool
import validation_agent
from agent_state import AgentState, IssueReport, IssueType, TriggerType

BROKEN_AVERAGE = '''def find_duplicates(items):
    return items


def average(numbers):
    """Mean of a list of numbers."""
    total = 0
    for n in numbers:
        total += i+n
    return total / len(numbers)
'''

FIXED_AVERAGE = '''def average(numbers):
    """Mean of a list of numbers."""
    total = 0
    for n in numbers:
        total += n
    return total / len(numbers)'''


# ── Fix 1: architect splices at the graph's function boundaries ──────────

def test_architect_replaces_whole_function_despite_bad_llm_lines(tmp_path, monkeypatch):
    path = tmp_path / "utils.py"
    path.write_text(BROKEN_AVERAGE)

    # the graph knows average spans lines 5-10
    monkeypatch.setattr(architect_agent, "get_entity_context", lambda name, fp: {
        "name": "average", "type": "Function", "start_line": 5, "end_line": 10,
        "calls": [], "called_by": [], "complexity": "O(n)"})
    monkeypatch.setattr(architect_agent, "complete", lambda *a, **k: types.SimpleNamespace(
        text=json.dumps({"fixed_function": FIXED_AVERAGE, "complexity_after": "O(n)",
                         "explanation": "", "improvement_summary": ""})))

    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=str(path))
    # the analyst LLM said lines 7-7: only "total = 0", as in the real incident
    state.issue_report = IssueReport(
        goal="fix average", description="NameError on i", issue_type=IssueType.BUG,
        entities_involved=["average"], affected_file=str(path),
        line_start=7, line_end=7, complexity_before="O(n)")

    state = architect_agent.architect_agent(state)

    assert state.fix.count("def average") == 1
    assert "i+n" not in state.fix
    assert validation_agent.check_syntax(state.fix) is None
    assert (state.issue_report.line_start, state.issue_report.line_end) == (5, 10)


# ── Fix 2: validator output parsing and regression rules ─────────────────

BASELINE_OUTPUT = """\
collecting ... collected 6 items

test_utils.py::test_find_duplicates_normal PASSED                        [ 16%]
test_utils.py::test_find_duplicates_empty PASSED                         [ 33%]
test_utils.py::test_find_duplicates_none PASSED                          [ 50%]
test_utils.py::test_average_normal_input FAILED                          [ 66%]
test_utils.py::test_average_empty_list FAILED                            [ 83%]
test_utils.py::test_average_single_element FAILED                        [100%]

=========================== short test summary info ============================
FAILED test_utils.py::test_average_normal_input - NameError: name 'i' is not ...
FAILED test_utils.py::test_average_single_element - NameError: name 'i' is no...
FAILED test_utils.py::test_average_empty_list - ZeroDivisionError: division b...
========================= 3 failed, 3 passed in 0.03s ==========================
"""

# verbatim shape of the fixed-file run that was wrongly accepted
COLLECTION_ERROR_OUTPUT = """\
collecting ... collected 0 items / 1 error

==================================== ERRORS ====================================
________________________ ERROR collecting test_utils.py ________________________
test_utils.py:4: in <module>
    from utils import find_duplicates, average
E     File "/code/utils.py", line 20
E       total += i+n
E   IndentationError: unexpected indent
=========================== short test summary info ============================
ERROR test_utils.py
!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
=============================== 1 error in 0.15s ===============================
"""


def test_parse_uses_bare_test_names():
    r = validation_agent.parse_pytest_output(BASELINE_OUTPUT)
    assert r["passing_tests"] == {"test_find_duplicates_normal", "test_find_duplicates_empty",
                                  "test_find_duplicates_none"}
    assert r["failing_tests"] == {"test_average_normal_input", "test_average_empty_list",
                                  "test_average_single_element"}
    assert (r["tests_run"], r["tests_passed"], r["collection_error"]) == (6, 3, False)


def test_collection_error_is_detected():
    r = validation_agent.parse_pytest_output(COLLECTION_ERROR_OUTPUT)
    assert r["collection_error"] is True
    assert r["passing_tests"] == set()


def test_previously_passing_tests_missing_after_fix_are_regressions():
    baseline = validation_agent.parse_pytest_output(BASELINE_OUTPUT)
    fixed = validation_agent.parse_pytest_output(COLLECTION_ERROR_OUTPUT)
    assert validation_agent.find_regressions(baseline, fixed) == baseline["passing_tests"]


def test_same_test_failing_with_a_new_message_is_not_a_regression():
    baseline = validation_agent.parse_pytest_output(BASELINE_OUTPUT)
    fixed = validation_agent.parse_pytest_output(
        BASELINE_OUTPUT.replace("NameError", "TypeError"))
    assert validation_agent.find_regressions(baseline, fixed) == set()


def _validate_with(monkeypatch, tmp_path, fix, baseline_out, fixed_out):
    src = tmp_path / "utils.py"
    src.write_text(BROKEN_AVERAGE)
    tests_dir = tmp_path / "generated_tests"
    tests_dir.mkdir()
    (tests_dir / "test_utils.py").write_text("def test_x():\n    pass\n")

    outputs = iter([baseline_out, fixed_out])

    def fake_run(tmp_dir, test_filename):
        out = next(outputs)
        return {"output": out, "error": None, **validation_agent.parse_pytest_output(out)}

    monkeypatch.setattr(validation_agent, "run_tests_in_sandbox", fake_run)
    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=str(src))
    state.issue_report = IssueReport(
        goal="", description="", issue_type=IssueType.BUG, entities_involved=["average"],
        affected_file=str(src), line_start=5, line_end=10)
    state.fix = fix
    return validation_agent.validation_agent(state).validation_result


def test_validator_rejects_fix_whose_tests_cannot_import(monkeypatch, tmp_path):
    # the fix parses, but the test module still fails to collect
    result = _validate_with(monkeypatch, tmp_path, BROKEN_AVERAGE.replace("i+n", "n"),
                            BASELINE_OUTPUT, COLLECTION_ERROR_OUTPUT)
    assert result.passed is False


def test_validator_rejects_unparseable_fix_before_running_docker(monkeypatch, tmp_path):
    def no_docker(*a, **k):
        raise AssertionError("sandbox must not run for a fix that doesn't parse")
    monkeypatch.setattr(validation_agent, "run_tests_in_sandbox", no_docker)
    src = tmp_path / "utils.py"
    src.write_text(BROKEN_AVERAGE)
    (tmp_path / "generated_tests").mkdir()
    (tmp_path / "generated_tests" / "test_utils.py").write_text("")
    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=str(src))
    state.issue_report = IssueReport(
        goal="", description="", issue_type=IssueType.BUG, entities_involved=["average"],
        affected_file=str(src), line_start=5, line_end=10)
    state.fix = "def average(numbers):\n    total = 0\n        total += n\n"
    result = validation_agent.validation_agent(state).validation_result
    assert result.passed is False
    assert "IndentationError" in result.error_message


def test_validator_accepts_fix_that_fixes_failures_without_regressions(monkeypatch, tmp_path):
    all_pass = BASELINE_OUTPUT.replace("FAILED  ", "PASSED  ")
    result = _validate_with(monkeypatch, tmp_path, BROKEN_AVERAGE.replace("i+n", "n"),
                            BASELINE_OUTPUT, all_pass)
    assert result.passed is True
    assert (result.tests_passed, result.tests_run) == (6, 6)


# ── Fix 3: commit refuses to write invalid Python ────────────────────────

def test_apply_fix_refuses_invalid_python_and_leaves_file_untouched(tmp_path):
    path = tmp_path / "utils.py"
    path.write_text(BROKEN_AVERAGE)
    with pytest.raises(ValueError, match="not valid Python"):
        commit_tool.apply_fix_to_disk(str(path), "def f(:\n")
    assert path.read_text() == BROKEN_AVERAGE
    assert [p.name for p in tmp_path.iterdir()] == ["utils.py"]
