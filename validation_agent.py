import ast
import os
import re
import shutil
import tempfile
from sandbox import run_in_sandbox
from test_generator import get_test_file
from agent_state import ValidationResult


def prepare_sandbox_package(original_filepath: str,
                             new_file_content: str,
                             test_file: str) -> str:
    """
    Creates a temp directory with:
    - The fixed file (new_file_content replaces the original)
    - The test file
    - Any other .py files in the same directory (dependencies)
    Returns the temp directory path.
    """
    tmp_dir = tempfile.mkdtemp(dir='/tmp')

    # copy all Python source files from the repo directory
    source_dir = os.path.dirname(original_filepath)
    for fname in os.listdir(source_dir):
        if fname.endswith('.py') and not fname.startswith('test_'):
            src = os.path.join(source_dir, fname)
            dst = os.path.join(tmp_dir, fname)
            shutil.copy2(src, dst)

    # overwrite the fixed file with new content
    filename   = os.path.basename(original_filepath)
    fixed_path = os.path.join(tmp_dir, filename)
    with open(fixed_path, "w") as f:
        f.write(new_file_content)

    # copy the test file
    test_filename = os.path.basename(test_file)
    test_dst      = os.path.join(tmp_dir, test_filename)
    shutil.copy2(test_file, test_dst)

    return tmp_dir


def prepare_baseline_package(original_filepath: str,
                              test_file: str) -> str:
    """
    Creates a temp directory with the ORIGINAL (unfixed) file.
    Used to establish which tests were already failing before the fix.
    """
    tmp_dir = tempfile.mkdtemp(dir='/tmp')

    source_dir = os.path.dirname(original_filepath)
    for fname in os.listdir(source_dir):
        if fname.endswith('.py') and not fname.startswith('test_'):
            src = os.path.join(source_dir, fname)
            dst = os.path.join(tmp_dir, fname)
            shutil.copy2(src, dst)

    # copy the test file
    test_filename = os.path.basename(test_file)
    test_dst      = os.path.join(tmp_dir, test_filename)
    shutil.copy2(test_file, test_dst)

    return tmp_dir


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


def run_tests_in_sandbox(tmp_dir: str, test_filename: str) -> dict:
    """
    Runs pytest inside a Docker container.
    Returns dict with passed, output, tests_run, tests_passed,
    and failing_tests (set of test names that failed).
    """
    import docker
    client = docker.from_env()

    try:
        output = client.containers.run(
            image="python:3.11-slim",
            command=(
                f"sh -c 'pip install pytest -q 2>/dev/null && "
                f"pytest {test_filename} -v --tb=short || true'"
            ),
            volumes={tmp_dir: {"bind": "/code", "mode": "rw"}},
            working_dir="/code",
            detach=False,
            stdout=True,
            stderr=True,
            remove=True,
            mem_limit="256m",
            network_mode="bridge"
        )

        output_str = (output.decode("utf-8")
                      if isinstance(output, bytes) else str(output))
        parsed = parse_pytest_output(output_str)
        return {
            "passed":  (not parsed["collection_error"] and not parsed["failing_tests"]
                        and bool(parsed["passing_tests"])),
            "output":  output_str,
            "error":   None,
            **parsed,
        }

    except docker.errors.ContainerError as e:
        error_output = e.stderr.decode("utf-8") if e.stderr else str(e)
        return {**_empty_run(), "output": error_output, "error": error_output}

    except Exception as e:
        return {**_empty_run(), "output": None, "error": str(e)}

    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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
    baseline_dir = prepare_baseline_package(
        original_filepath=state.issue_report.affected_file,
        test_file=test_file
    )
    test_filename    = os.path.basename(test_file)
    baseline_result  = run_tests_in_sandbox(baseline_dir, test_filename)
    baseline_failing = baseline_result["failing_tests"]

    print(f"  [Validator] Baseline: "
          f"{baseline_result['tests_passed']}/{baseline_result['tests_run']} passing, "
          f"{len(baseline_failing)} pre-existing failure(s)")

    if baseline_failing:
        print(f"  [Validator] Pre-existing failures (will be ignored): "
              f"{', '.join(baseline_failing)}")

    # ── Run 2: Fixed file ─────────────────────────────────────────
    print(f"  [Validator] Running tests on fixed file...")
    fixed_dir = prepare_sandbox_package(
        original_filepath=state.issue_report.affected_file,
        new_file_content=state.fix,
        test_file=test_file
    )
    fixed_result  = run_tests_in_sandbox(fixed_dir, test_filename)

    # ── Compare: regressions = tests that passed before but don't pass now
    # (failing, erroring, or missing because the module no longer imports)
    regressions = find_regressions(baseline_result, fixed_result)

    if fixed_result["collection_error"]:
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