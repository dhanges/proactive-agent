"""
Block 2 acceptance tests against a real Docker daemon (`make test-integration`).
The first run builds the small sandbox image, which needs network once.
"""
import time

import pytest

import sandbox
import validation_agent
from agent_state import AgentState, IssueReport, IssueType, TriggerType
from tests.test_sandbox import FIXED_SERVICE, make_repo

pytestmark = pytest.mark.integration


def _run_single_test(tmp_path, test_source, timeout=None):
    repo = tmp_path / "r"
    (repo / ".git").mkdir(parents=True)
    (repo / "m.py").write_text("X = 1\n")
    (repo / "generated_tests").mkdir()
    (repo / "generated_tests" / "test_m.py").write_text(test_source)
    pkg, rel = sandbox.build_package(str(repo / "m.py"), str(repo / "generated_tests" / "test_m.py"))
    return validation_agent.run_tests_in_sandbox(pkg, rel, timeout=timeout)


def test_fix_to_a_file_importing_from_another_folder_validates(tmp_path):
    repo = make_repo(tmp_path)
    service = str(repo / "app" / "service.py")
    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=service)
    state.issue_report = IssueReport(
        goal="quadruple returns 4x", description="returns 3x", issue_type=IssueType.BUG,
        entities_involved=["quadruple"], affected_file=service, line_start=4, line_end=5)
    state.fix = FIXED_SERVICE
    result = validation_agent.validation_agent(state).validation_result
    assert result.passed is True, result.sandbox_output
    assert (result.tests_passed, result.tests_run) == (1, 1)


def test_network_connections_fail_inside_the_sandbox(tmp_path):
    result = _run_single_test(tmp_path, """
import socket

def test_can_reach_the_internet():
    socket.create_connection(("1.1.1.1", 53), timeout=3).close()
""")
    assert result["failing_tests"] == {"test_can_reach_the_internet"}
    assert result["passed"] is False


def test_infinite_loop_is_killed_at_the_timeout_and_reported_as_failure(tmp_path):
    start = time.monotonic()
    result = _run_single_test(tmp_path, """
def test_never_ends():
    while True:
        pass
""", timeout=5)
    elapsed = time.monotonic() - start
    assert result["timed_out"] is True
    assert result["passed"] is False
    assert elapsed < 30
