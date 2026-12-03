"""
Block 2 unit tests (no Docker): what goes into the sandbox, how the
container is locked down, timeouts, and that only one runner exists.
"""
import os
import re
import subprocess
import sys

import pytest
import requests

import sandbox
import validation_agent
from agent_state import AgentState, IssueReport, IssueType, TriggerType

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BUGGY_SERVICE = '''from lib.helpers import double


def quadruple(x):
    return double(x) + x
'''
FIXED_SERVICE = BUGGY_SERVICE.replace("double(x) + x", "double(double(x))")
TEST_SERVICE = '''import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from service import quadruple


def test_quadruple():
    assert quadruple(3) == 12
'''


def make_repo(tmp_path):
    """A repo where app/service.py imports from lib/ (another folder)."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "lib").mkdir()
    (repo / "lib" / "__init__.py").write_text("")
    (repo / "lib" / "helpers.py").write_text("def double(x):\n    return 2 * x\n")
    (repo / "app" / "generated_tests").mkdir(parents=True)
    (repo / "app" / "service.py").write_text(BUGGY_SERVICE)
    (repo / "app" / "generated_tests" / "test_service.py").write_text(TEST_SERVICE)
    (repo / "venv").mkdir()
    (repo / "venv" / "junk.py").write_text("raise SystemExit('venv must not be copied')\n")
    (repo / ".gitignore").write_text("private_data/\n")
    (repo / "private_data").mkdir()
    (repo / "private_data" / "dump.csv").write_text("a,b\n")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-not-for-the-sandbox\n")
    (repo / ".env.local").write_text("TOKEN=also-secret\n")
    return repo


def package_files(pkg):
    return {os.path.relpath(os.path.join(d, f), pkg)
            for d, _, files in os.walk(pkg) for f in files}


# ── Criterion 1 (unit level): cross-folder imports resolve ───────────────

def test_package_copies_the_whole_repo_with_the_test_next_to_the_module(tmp_path):
    repo = make_repo(tmp_path)
    pkg, test_rel = sandbox.build_package(
        str(repo / "app" / "service.py"),
        str(repo / "app" / "generated_tests" / "test_service.py"),
        new_content=FIXED_SERVICE)
    try:
        files = package_files(pkg)
        assert {"lib/helpers.py", "lib/__init__.py", "app/service.py",
                "app/test_service.py", ".gitignore"} <= files
        assert test_rel == os.path.join("app", "test_service.py")
        assert open(os.path.join(pkg, "app", "service.py")).read() == FIXED_SERVICE
        # ignore rules: venv, gitignored paths, generated_tests are not copied
        assert not any(f.startswith(("venv/", "private_data/", "app/generated_tests/"))
                       for f in files)
    finally:
        sandbox.shutil.rmtree(pkg, ignore_errors=True)


def test_env_files_are_never_copied_even_when_not_gitignored(tmp_path):
    repo = make_repo(tmp_path)
    (repo / ".env.example").write_text("OPENAI_API_KEY=\n")
    pkg, _ = sandbox.build_package(str(repo / "app" / "service.py"),
                                   str(repo / "app" / "generated_tests" / "test_service.py"))
    try:
        files = package_files(pkg)
        assert ".env" not in files and ".env.local" not in files
        assert ".env.example" in files
    finally:
        sandbox.shutil.rmtree(pkg, ignore_errors=True)


def test_repo_root_is_the_nearest_git_ancestor_else_the_files_directory(tmp_path):
    repo = make_repo(tmp_path)
    assert sandbox.find_repo_root(str(repo / "app" / "service.py")) == str(repo)
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "m.py").write_text("")
    assert sandbox.find_repo_root(str(loose / "m.py")) == str(loose)


def test_sandbox_pytest_command_resolves_cross_folder_imports(tmp_path):
    """Run the sandbox's own pytest command locally (no Docker) on the package."""
    repo = make_repo(tmp_path)
    results = {}
    for label, content in (("buggy", None), ("fixed", FIXED_SERVICE)):
        pkg, test_rel = sandbox.build_package(
            str(repo / "app" / "service.py"),
            str(repo / "app" / "generated_tests" / "test_service.py"), new_content=content)
        cmd = sandbox.pytest_command(test_rel, code_dir=pkg)
        cmd[0] = sys.executable
        out = subprocess.run(cmd, cwd=pkg, capture_output=True, text=True,
                             env={**os.environ, **sandbox.container_env(code_dir=pkg)})
        sandbox.shutil.rmtree(pkg, ignore_errors=True)
        results[label] = validation_agent.parse_pytest_output(out.stdout)
    # the import from lib/ resolves in both runs; only the logic differs
    assert results["buggy"]["collection_error"] is False
    assert results["buggy"]["failing_tests"] == {"test_quadruple"}
    assert results["fixed"]["passing_tests"] == {"test_quadruple"}


# ── Criteria 2 and 3 (unit level): locked-down container and timeout ─────

class FakeContainer:
    def __init__(self, wait_exc=None, logs=b"collected 0 items\n"):
        self.wait_exc, self._logs = wait_exc, logs
        self.killed = self.removed = False

    def wait(self, timeout=None):
        self.wait_timeout = timeout
        if self.wait_exc:
            raise self.wait_exc
        return {"StatusCode": 0}

    def kill(self):
        self.killed = True

    def logs(self, stdout=True, stderr=True):
        return self._logs

    def remove(self, force=False):
        self.removed = True


class FakeDocker:
    def __init__(self, container):
        self.container, self.run_kwargs = container, None
        self.containers = self

    def run(self, **kwargs):
        self.run_kwargs = kwargs
        return self.container


@pytest.fixture
def fake_docker(monkeypatch):
    def install(container):
        client = FakeDocker(container)
        monkeypatch.setattr(sandbox, "_docker", lambda: client)
        monkeypatch.setattr(sandbox, "ensure_image", lambda: "sandbox-image:test")
        return client
    return install


def test_container_runs_with_no_network_no_capabilities_and_resource_limits(fake_docker, tmp_path):
    client = fake_docker(FakeContainer())
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    sandbox.run_pytest(str(pkg), "app/test_service.py")
    kw = client.run_kwargs
    assert kw["network_mode"] == "none"
    assert kw["cap_drop"] == ["ALL"]
    assert kw["pids_limit"] == 128
    assert kw["mem_limit"] == "256m"
    assert kw["detach"] is True
    assert kw["volumes"][str(pkg)]["mode"] == "ro"
    assert kw["environment"]["PYTHONPATH"] == sandbox.CODE_DIR
    assert client.container.wait_timeout == 60
    assert client.container.removed
    assert not pkg.exists()  # package is cleaned up


def test_timeout_kills_the_container_and_reports_a_failure(fake_docker, tmp_path):
    container = FakeContainer(wait_exc=requests.exceptions.ReadTimeout("Read timed out."),
                              logs=b"test_x.py::test_loop ")
    fake_docker(container)
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    result = sandbox.run_pytest(str(pkg), "test_x.py", timeout=5)
    assert result["timed_out"] is True
    assert "timed out after 5s" in result["error"]
    assert container.killed and container.removed
    assert not pkg.exists()


def test_validator_fails_a_fix_whose_tests_time_out(monkeypatch, tmp_path):
    repo = make_repo(tmp_path)
    runs = iter([
        {"output": "app/test_service.py::test_quadruple FAILED\n", "error": None,
         "timed_out": False, "exit_code": 1},
        {"output": "", "error": "sandbox timed out after 60s", "timed_out": True,
         "exit_code": None},
    ])
    monkeypatch.setattr(sandbox, "run_pytest", lambda pkg, test, timeout=None: (
        sandbox.shutil.rmtree(pkg, ignore_errors=True), next(runs))[1])
    state = AgentState(trigger_type=TriggerType.FILE_WATCH,
                       trigger_file=str(repo / "app" / "service.py"))
    state.issue_report = IssueReport(
        goal="", description="", issue_type=IssueType.BUG, entities_involved=["quadruple"],
        affected_file=str(repo / "app" / "service.py"), line_start=4, line_end=5)
    state.fix = FIXED_SERVICE
    # the generated test lives where get_test_file expects it
    result = validation_agent.validation_agent(state).validation_result
    assert result.passed is False
    assert "timed out" in (result.error_message or "")


# ── Criterion 4: one sandbox runner ──────────────────────────────────────

def _source_files():
    skip = {"tests", "proactive-agent-main", "sample_repo", "venv", ".venv", ".git"}
    for d, dirs, files in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x not in skip and not x.startswith(".")]
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(d, f)


def test_only_one_sandbox_runner_exists():
    runners = []
    for path in _source_files():
        text = open(path).read()
        runners += [os.path.relpath(path, ROOT)] * len(re.findall(r"containers\.run\(", text))
        assert "def run_in_sandbox" not in text, path
    assert runners == ["sandbox.py"]


def test_sandbox_image_pins_the_same_pytest_as_requirements():
    reqs = open(os.path.join(ROOT, "requirements.txt")).read()
    assert f"pytest=={sandbox.PYTEST_VERSION}" in reqs
    assert f"pytest=={sandbox.PYTEST_VERSION}" in sandbox.DOCKERFILE


# ── Size cap on the repo copy ────────────────────────────────────────────

def test_repo_over_the_file_cap_is_refused_naming_the_limit(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(sandbox, "MAX_FILES", 3)
    before = set(os.listdir("/tmp"))
    with pytest.raises(sandbox.SandboxTooLarge, match="SANDBOX_MAX_FILES=3"):
        sandbox.build_package(str(repo / "app" / "service.py"),
                              str(repo / "app" / "generated_tests" / "test_service.py"))
    leftover = {d for d in set(os.listdir("/tmp")) - before if d.startswith("proactive-sandbox-")}
    assert not leftover  # nothing half-copied is left behind


def test_repo_over_the_size_cap_is_refused_naming_the_limit(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    (repo / "lib" / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    monkeypatch.setattr(sandbox, "MAX_MB", 1)
    with pytest.raises(sandbox.SandboxTooLarge, match="SANDBOX_MAX_MB=1"):
        sandbox.build_package(str(repo / "app" / "service.py"),
                              str(repo / "app" / "generated_tests" / "test_service.py"))


def test_validation_fails_with_a_clear_message_when_the_repo_is_too_big(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setattr(sandbox, "MAX_FILES", 3)
    monkeypatch.setattr(sandbox, "run_pytest", lambda *a, **k: pytest.fail("must not run"))
    state = AgentState(trigger_type=TriggerType.FILE_WATCH,
                       trigger_file=str(repo / "app" / "service.py"))
    state.issue_report = IssueReport(
        goal="", description="", issue_type=IssueType.BUG, entities_involved=["quadruple"],
        affected_file=str(repo / "app" / "service.py"), line_start=4, line_end=5)
    state.fix = FIXED_SERVICE
    result = validation_agent.validation_agent(state).validation_result
    assert result.passed is False
    assert "SANDBOX_MAX_FILES=3" in result.error_message


def test_default_caps():
    assert (sandbox.MAX_FILES, sandbox.MAX_MB) == (5000, 50)
