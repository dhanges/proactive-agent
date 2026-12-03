import ast
import os
import re

import sandbox
import timings
from test_generator import get_test_file
from agent_state import ValidationResult


# "test_utils.py::test_average_empty PASSED   [ 16%]" (pytest -v result lines)
_RESULT_LINE = re.compile(
    r"^\S+?::(?P<name>\S+)\s+(?P<status>PASSED|FAILED|ERROR|XFAIL|XPASS|SKIPPED)\b")


def _empty_run() -> dict:
    return {"passed": False, "tests_run": 0, "tests_passed": 0,
            "passing_tests": set(), "failing_tests": set(),
            "collection_error": True}


def parse_pytest_output(output: str) -> dict:
    """
    Per-test results from `pytest -v` output, keyed by bare test name.
    Names come from the -v result lines, not the short summary, so a
    "FAILED x::test_a - NameError: ..." suffix never becomes part of the name.
    collection_error is True when pytest could not import the test module
    (e.g. the fixed file has a SyntaxError): no test results exist then, and
    that must never count as "no regressions".
    """
    passing, failing = set(), set()
    collection_error = False
    for raw in output.splitlines():
        line = raw.strip()
        m = _RESULT_LINE.match(line)
        if m:
            if m["status"] in ("PASSED", "XFAIL"):
                passing.add(m["name"])
            elif m["status"] in ("FAILED", "ERROR", "XPASS"):
                failing.add(m["name"])
            continue
        if (line.startswith("ERROR collecting") or "error during collection" in line
                or "errors during collection" in line
                or (line.startswith("ERROR ") and "::" not in line)):
            collection_error = True
    return {"tests_run": len(passing) + len(failing),
            "tests_passed": len(passing),
            "passing_tests": passing,
            "failing_tests": failing,
            "collection_error": collection_error}


def run_tests_in_sandbox(package_dir: str, test_relpath: str, timeout: int = None) -> dict:
    """
    Run pytest on a sandbox package (see sandbox.run_pytest) and parse the
    per-test results. A run that timed out never counts as passed.
    """
    raw = sandbox.run_pytest(package_dir, test_relpath, timeout=timeout)
    if raw["output"] is None:
        return {**_empty_run(), "output": None, "error": raw["error"], "timed_out": False}
    parsed = parse_pytest_output(raw["output"])
    return {
        "passed":    (not raw["timed_out"] and not parsed["collection_error"]
                      and not parsed["failing_tests"] and bool(parsed["passing_tests"])),
        "output":    raw["output"],
        "error":     raw["error"],
        "timed_out": raw["timed_out"],
        **parsed,
    }


def find_regressions(baseline: dict, fixed: dict) -> set:
    """Tests that passed on the original file but do not pass on the fixed one."""
    return baseline["passing_tests"] - fixed["passing_tests"]


def check_syntax(source: str, filename: str = "<fix>"):
    """None if source parses as Python, else a one-line error description."""
    try:
        ast.parse(source, filename=filename)
        return None
    except SyntaxError as e:
        return f"{type(e).__name__}: {e.msg} (line {e.lineno})"


def validation_agent(state) -> object:
    """
    Baseline-aware validation.

    Run 1 — baseline: run tests against the ORIGINAL file.
             Record which tests were already failing.

    Run 2 — fixed: run tests against the FIXED file.
             A fix PASSES if:
               - No previously-passing test now fails (regression check)
               - At least one test passes
             A fix FAILS if:
               - Any test that was passing before now fails (regression)
    """
    from agent_state import PipelineState

    print(f"\n[Validator] Validating fix for: {state.issue_report.affected_file}")
    state.state = PipelineState.VALIDATING

    test_file = get_test_file(state.issue_report.affected_file)

    if not os.path.exists(test_file):
        print(f"  [Validator] No test file found — run scan first.")
        state.validation_result = ValidationResult(
            passed=False,
            sandbox_output="No test file found",
            error_message="Test file missing — run scan to generate tests"
        )
        return state

    print(f"  [Validator] Using test file: {test_file}")

    # a fix that isn't valid Python can't pass; fail fast without Docker and
    # hand the error to the Architect for the retry
    syntax_error = check_syntax(state.fix, state.issue_report.affected_file)
    if syntax_error:
        print(f"  [Validator] FAILED — fix is not valid Python: {syntax_error}")
        state.validation_result = ValidationResult(
            passed=False,
            sandbox_output=f"Fixed file does not parse: {syntax_error}",
            error_message=syntax_error,
        )
        return state

    # ── Run 1: Baseline (original file) ──────────────────────────
    print(f"  [Validator] Running baseline (original file)...")
    with timings.stage(state.run_id, "validate_baseline", attempt=state.retry_count):
        try:
            baseline_dir, test_relpath = sandbox.build_package(
                state.issue_report.affected_file, test_file)
        except sandbox.SandboxTooLarge as e:
            baseline_dir, too_large = None, e
        if baseline_dir is not None:
            baseline_result = run_tests_in_sandbox(baseline_dir, test_relpath)
    if baseline_dir is None:
        print(f"  [Validator] FAILED — {too_large}")
        state.validation_result = ValidationResult(
            passed=False, sandbox_output=str(too_large), error_message=str(too_large))
        return state
    baseline_failing = baseline_result["failing_tests"]

    print(f"  [Validator] Baseline: "
          f"{baseline_result['tests_passed']}/{baseline_result['tests_run']} passing, "
          f"{len(baseline_failing)} pre-existing failure(s)")

    if baseline_failing:
        print(f"  [Validator] Pre-existing failures (will be ignored): "
              f"{', '.join(baseline_failing)}")

    # ── Run 2: Fixed file ─────────────────────────────────────────
    print(f"  [Validator] Running tests on fixed file...")
    with timings.stage(state.run_id, "validate_fixed", attempt=state.retry_count):
        fixed_dir, test_relpath = sandbox.build_package(
            state.issue_report.affected_file, test_file, new_content=state.fix)
        fixed_result = run_tests_in_sandbox(fixed_dir, test_relpath)

    # ── Compare: regressions = tests that passed before but don't pass now
    # (failing, erroring, or missing because the module no longer imports)
    regressions = find_regressions(baseline_result, fixed_result)

    if fixed_result.get("timed_out"):
        print(f"  [Validator] Tests on the fixed file timed out")
        regressions = regressions or {"<timeout>"}
        overall_passed = False
    elif fixed_result["collection_error"]:
        print(f"  [Validator] Test module failed to import against the fixed file")
        regressions = regressions or {"<collection error>"}
        overall_passed = False
    elif regressions:
        print(f"  [Validator] REGRESSIONS detected: {', '.join(regressions)}")
        overall_passed = False
    elif fixed_result["tests_passed"] == 0 and fixed_result["tests_run"] == 0:
        # no tests ran at all — something is wrong
        print(f"  [Validator] No tests ran — check test file")
        overall_passed = False
    else:
        overall_passed = True

    # build a useful sandbox output for the Architect on retry
    combined_output = (
        f"=== BASELINE (original file) ===\n"
        f"{baseline_result['output'] or ''}\n\n"
        f"=== FIXED FILE ===\n"
        f"{fixed_result['output'] or ''}\n\n"
        f"=== REGRESSIONS (new failures introduced by fix) ===\n"
        f"{chr(10).join(regressions) if regressions else 'none'}\n"
    )

    tests_passed = fixed_result["tests_passed"]
    tests_run    = fixed_result["tests_run"]

    state.validation_result = ValidationResult(
        passed=overall_passed,
        sandbox_output=combined_output,
        error_message=fixed_result.get("error"),
        tests_run=tests_run,
        tests_passed=tests_passed
    )

    if overall_passed:
        print(f"  [Validator] PASSED — "
              f"{tests_passed}/{tests_run} tests, "
              f"0 regressions")
    else:
        print(f"  [Validator] FAILED — "
              f"{len(regressions)} regression(s): "
              f"{', '.join(regressions)}")

    return state