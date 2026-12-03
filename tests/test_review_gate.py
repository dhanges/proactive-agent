"""
Block 3: review gate (proposed_fixes), approve/reject/stale, AUTO_APPLY,
and actor attribution (triggered_by / decided_by / approved_by).
"""
import os
import shutil
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

import actor
import api
import cli
import commit_tool
import fixes
import orchestrator
import watcher
from agent_state import (AgentState, IssueReport, IssueType, TriggerType,
                         ValidationResult)
from hashing import file_hash

ORIGINAL = "def average(numbers):\n    total = 0\n    for n in numbers:\n        total += i+n\n    return total / len(numbers)\n"
FIXED = ORIGINAL.replace("i+n", "n")


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    monkeypatch.setattr(fixes, "engine", engine)
    fixes.init_store()
    return engine


@pytest.fixture
def ledger(monkeypatch):
    rows = []
    monkeypatch.setattr(commit_tool, "write_log", lambda entry: rows.append(dict(entry)))
    return rows


@pytest.fixture
def graph(monkeypatch):
    calls = []
    monkeypatch.setattr(commit_tool, "set_graph_flags",
                        lambda fp, entities, is_buggy, complexity=None:
                        calls.append((fp, tuple(entities), is_buggy, complexity)))
    return calls


@pytest.fixture
def validated(tmp_path):
    """A pipeline state whose fix has passed validation, as commit_tool receives it."""
    def make(triggered_by="dev@example.com", trigger=TriggerType.FILE_WATCH, prompt=None):
        path = tmp_path / "utils.py"
        path.write_text(ORIGINAL)
        state = AgentState(trigger_type=trigger, trigger_file=str(path), user_prompt=prompt,
                           triggered_by=triggered_by)
        state.issue_report = IssueReport(
            goal="fix average", description="NameError on i", issue_type=IssueType.BUG,
            entities_involved=["average"], affected_file=str(path), line_start=1, line_end=5,
            complexity_before="O(n)")
        state.fix = FIXED
        state.base_hash = file_hash(str(path))
        state.complexity_after = "O(n)"
        state._diff = "--- a\n+++ b\n-        total += i+n\n+        total += n\n"
        state._improvement = "before: O(n) — after: O(n) — bug fixed"
        state.validation_result = ValidationResult(
            passed=True, sandbox_output="1 passed", tests_run=1, tests_passed=1)
        return path, state
    return make


# ── Criterion 1: default = pending proposal, file untouched ──────────────

def test_default_validated_fix_creates_pending_proposal_and_leaves_file(
        store, ledger, graph, validated, monkeypatch):
    monkeypatch.delenv("AUTO_APPLY", raising=False)
    path, state = validated()
    commit_tool.commit_tool(state)

    assert path.read_text() == ORIGINAL
    assert ledger == []          # the ledger records fixes that landed, at approval
    p = fixes.get(state.proposal_id)
    assert p["status"] == "pending"
    assert p["affected_file"] == str(path)
    assert p["entity"] == "average"
    assert p["new_content_hash"] == fixes.content_hash(FIXED)
    assert p["base_hash"] == file_hash(str(path))
    assert (p["tests_run"], p["tests_passed"], p["retry_count"]) == (1, 1, 0)
    assert p["triggered_by"] == "dev@example.com"
    assert [x["id"] for x in fixes.list_proposals(status="pending")] == [state.proposal_id]


# ── Criterion 2: approve writes, ledgers approved_by, no re-trigger ──────

def test_approve_writes_file_ledger_row_and_does_not_retrigger(
        store, ledger, graph, validated, monkeypatch):
    path, state = validated()
    commit_tool.commit_tool(state)

    result = fixes.approve(state.proposal_id, actor="reviewer@example.com")

    assert path.read_text() == FIXED
    assert result["status"] == "approved"
    p = fixes.get(state.proposal_id)
    assert (p["status"], p["decided_by"]) == ("approved", "reviewer@example.com")
    assert p["decided_at"] is not None
    assert len(ledger) == 1
    row = ledger[0]
    assert row["approved_by"] == "reviewer@example.com"
    assert row["triggered_by"] == "dev@example.com"
    assert row["validation_passed"] is True and row["affected_file"] == str(path)
    assert graph[-1] == (str(path), ("average",), False, "O(n)")

    # the watcher sees the approval's write as the agent's own: no pipeline run
    calls = []
    monkeypatch.setattr(watcher, "update_file",
                        lambda parsed: {"skipped": False, "changed": ["average"], "removed": []})
    import complexity_analyzer
    monkeypatch.setattr(complexity_analyzer, "update_complexity_in_graph",
                        lambda fp, only=None: None)
    monkeypatch.setattr(orchestrator, "run_pipeline", lambda *a, **k: calls.append(a))
    watcher.CodeChangeHandler(str(path.parent))._process(os.path.realpath(str(path)))
    assert calls == []


def test_a_decided_proposal_cannot_be_decided_again(store, ledger, graph, validated):
    _, state = validated()
    commit_tool.commit_tool(state)
    fixes.approve(state.proposal_id, actor="a")
    with pytest.raises(fixes.NotPending):
        fixes.approve(state.proposal_id, actor="b")
    with pytest.raises(fixes.NotPending):
        fixes.reject(state.proposal_id, actor="b")
    assert len(ledger) == 1


# ── Criterion 3: reject leaves the file and records the reason ───────────

def test_reject_leaves_file_and_records_reason(store, ledger, graph, validated):
    path, state = validated()
    commit_tool.commit_tool(state)
    fixes.reject(state.proposal_id, actor="reviewer@example.com", reason="changes the API")
    assert path.read_text() == ORIGINAL
    p = fixes.get(state.proposal_id)
    assert (p["status"], p["reason"], p["decided_by"]) == (
        "rejected", "changes the API", "reviewer@example.com")
    assert ledger == []
    assert graph[-1] == (str(path), ("average",), False, None)  # flag cleared


# ── Criterion 4: file changed since the proposal → 409 and stale ─────────

def test_approve_refuses_when_file_changed_and_marks_stale(store, ledger, graph, validated):
    path, state = validated()
    commit_tool.commit_tool(state)
    path.write_text(ORIGINAL + "\n# edited by a human\n")
    with pytest.raises(fixes.StaleProposal):
        fixes.approve(state.proposal_id, actor="reviewer@example.com")
    assert path.read_text().endswith("# edited by a human\n")
    assert fixes.get(state.proposal_id)["status"] == "stale"
    assert ledger == []


def test_api_approve_of_changed_file_returns_409_and_marks_stale(store, ledger, graph, validated):
    path, state = validated()
    commit_tool.commit_tool(state)
    path.write_text("x = 1\n")
    r = TestClient(api.app).post(f"/api/fixes/{state.proposal_id}/approve",
                                 headers={"X-Actor": "reviewer@example.com"})
    assert r.status_code == 409
    assert r.json()["proposal"]["status"] == "stale"
    assert fixes.get(state.proposal_id)["status"] == "stale"


# ── Criterion 5: AUTO_APPLY=true writes straight to disk as before ───────

def test_auto_apply_writes_straight_to_disk(store, ledger, graph, validated, monkeypatch):
    monkeypatch.setenv("AUTO_APPLY", "true")
    path, state = validated()
    commit_tool.commit_tool(state)
    assert path.read_text() == FIXED
    assert fixes.list_proposals() == []
    assert len(ledger) == 1
    assert ledger[0]["approved_by"] == "auto-apply"
    assert ledger[0]["triggered_by"] == "dev@example.com"


# ── Criterion 6: non-empty triggered_by everywhere ───────────────────────

def test_triggered_by_defaults_to_unknown_never_empty(store, ledger, graph, validated, monkeypatch):
    _, state = validated(triggered_by="")
    commit_tool.commit_tool(state)
    assert fixes.get(state.proposal_id)["triggered_by"] == "unknown"
    assert AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file="x").triggered_by == "unknown"

    monkeypatch.setenv("AUTO_APPLY", "true")
    _, state = validated(triggered_by=None)
    commit_tool.commit_tool(state)
    assert ledger[-1]["triggered_by"] == "unknown"


def test_failed_runs_are_ledgered_with_triggered_by(store, ledger, graph, validated):
    _, state = validated()
    state.validation_result.passed = False
    commit_tool.log_failure(state)
    assert ledger[-1]["triggered_by"] == "dev@example.com"
    assert ledger[-1]["approved_by"] is None


@pytest.mark.skipif(shutil.which("git") is None,
                    reason="needs the git binary; the no-git fallback is tested below")
def test_watch_actor_is_the_repos_git_user_email(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "watcher@example.com"],
                   check=True)
    assert actor.git_actor(str(tmp_path)) == "watcher@example.com"
    assert watcher.CodeChangeHandler(str(tmp_path)).actor == "watcher@example.com"


def test_git_actor_reads_git_config_when_git_is_not_installed(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        "[core]\n\tbare = false\n[user]\n\tname = Dev\n\temail = nogit@example.com\n")
    (tmp_path / "pkg").mkdir()

    def no_git(*a, **k):
        raise FileNotFoundError("git")
    monkeypatch.setattr(actor.subprocess, "run", no_git)
    assert actor.git_actor(str(tmp_path / "pkg")) == "nogit@example.com"
    assert actor.git_actor(str(tmp_path / "missing")) in ("nogit@example.com", "unknown")


def test_watch_trigger_passes_the_actor_into_the_pipeline(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("def f():\n    return 1\n")
    monkeypatch.setattr(watcher, "update_file",
                        lambda parsed: {"skipped": False, "changed": ["f"], "removed": []})
    import complexity_analyzer
    monkeypatch.setattr(complexity_analyzer, "update_complexity_in_graph",
                        lambda fp, only=None: None)
    seen = []
    monkeypatch.setattr(orchestrator, "run_pipeline",
                        lambda fp, changed_entities=None, triggered_by=None: seen.append(triggered_by))
    monkeypatch.setattr(actor, "git_actor", lambda path: "watcher@example.com")
    watcher.CodeChangeHandler(str(tmp_path))._process(os.path.realpath(str(path)))
    assert seen == ["watcher@example.com"]


def test_queued_runs_keep_their_actor(tmp_path):
    orchestrator._pipeline_queue.clear()
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    with orchestrator._queue_lock:
        orchestrator._enqueue(str(f), None, ["f"], "dev@example.com")
        item = orchestrator._next_runnable()
    assert item["triggered_by"] == "dev@example.com"


# ── API and actor header ─────────────────────────────────────────────────

def test_api_lists_pending_and_records_x_actor_on_decisions(store, ledger, graph, validated):
    client = TestClient(api.app)
    _, s1 = validated()
    commit_tool.commit_tool(s1)
    r = client.get("/api/fixes", params={"status": "pending"})
    assert r.status_code == 200
    items = r.json()["data"]
    assert [i["id"] for i in items] == [s1.proposal_id]
    assert "new_content" not in items[0] and items[0]["diff"]

    r = client.post(f"/api/fixes/{s1.proposal_id}/reject", json={"reason": "not now"},
                    headers={"X-Actor": "alice"})
    assert r.status_code == 200
    p = fixes.get(s1.proposal_id)
    assert (p["decided_by"], p["reason"]) == ("alice", "not now")
    assert client.post(f"/api/fixes/{s1.proposal_id}/approve").status_code == 409
    assert client.post("/api/fixes/9999/approve").status_code == 404


def test_api_decisions_without_header_are_by_unknown(store, ledger, graph, validated):
    _, state = validated()
    commit_tool.commit_tool(state)
    assert TestClient(api.app).post(f"/api/fixes/{state.proposal_id}/approve").status_code == 200
    assert fixes.get(state.proposal_id)["decided_by"] == "unknown"
    assert ledger[-1]["approved_by"] == "unknown"


def test_api_prompt_passes_x_actor_as_triggered_by(monkeypatch):
    import db
    import limits

    class S:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def run(self, *a, **k):
            class R:
                def single(self): return {"count": 1}
            return R()

    class D:
        def session(self): return S()

    monkeypatch.setattr(db, "get_driver", lambda: D())
    monkeypatch.setattr(limits, "_prompt_minute", limits.SlidingWindowLimiter(5, 60))
    monkeypatch.setattr(limits, "_prompt_day", limits.SlidingWindowLimiter(50, 86400))
    monkeypatch.setattr(api, "find_relevant_file", lambda path, prompt: ["/repo/a.py"])
    seen = []
    monkeypatch.setattr(orchestrator, "run_pipeline",
                        lambda fp, user_prompt=None, triggered_by=None: seen.append(triggered_by))
    r = TestClient(api.app).post("/api/prompt", json={"path": "/repo", "prompt": "fix f"},
                                 headers={"X-Actor": "bob"})
    assert r.status_code == 200
    assert seen == ["bob"]


# ── CLI ──────────────────────────────────────────────────────────────────

def test_cli_fixes_list_approve_reject(store, ledger, graph, validated, monkeypatch, capsys):
    path, s1 = validated()
    commit_tool.commit_tool(s1)

    monkeypatch.setattr(sys, "argv", ["cli.py", "fixes", "list"])
    cli.main()
    out = capsys.readouterr().out
    assert f"#{s1.proposal_id}" in out and "pending" in out and "average" in out

    monkeypatch.setattr(sys, "argv", ["cli.py", "fixes", "approve", str(s1.proposal_id),
                                      "--actor", "carol"])
    cli.main()
    assert path.read_text() == FIXED
    assert fixes.get(s1.proposal_id)["decided_by"] == "carol"

    path.write_text(ORIGINAL)
    s2 = validated()[1]
    commit_tool.commit_tool(s2)
    monkeypatch.setattr(sys, "argv", ["cli.py", "fixes", "reject", str(s2.proposal_id),
                                      "--reason", "dup", "--actor", "carol"])
    cli.main()
    assert fixes.get(s2.proposal_id)["status"] == "rejected"


def test_cli_approve_of_stale_proposal_exits_nonzero(store, ledger, graph, validated, monkeypatch):
    path, state = validated()
    commit_tool.commit_tool(state)
    path.write_text("changed\n")
    monkeypatch.setattr(sys, "argv", ["cli.py", "fixes", "approve", str(state.proposal_id)])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code != 0
    assert fixes.get(state.proposal_id)["status"] == "stale"


# ── Architect records the base the fix was computed from ─────────────────

def test_architect_records_base_hash_of_the_file_it_read(tmp_path, monkeypatch):
    import json
    import types
    import architect_agent
    path = tmp_path / "utils.py"
    path.write_text(ORIGINAL)
    monkeypatch.setattr(architect_agent, "get_entity_context", lambda n, f: {
        "name": "average", "type": "Function", "start_line": 1, "end_line": 5,
        "calls": [], "called_by": [], "complexity": "O(n)"})
    monkeypatch.setattr(architect_agent, "complete", lambda *a, **k: types.SimpleNamespace(
        text=json.dumps({"fixed_function": FIXED.rstrip("\n"), "complexity_after": "O(n)",
                         "explanation": "", "improvement_summary": ""})))
    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=str(path))
    state.issue_report = IssueReport(
        goal="", description="", issue_type=IssueType.BUG, entities_involved=["average"],
        affected_file=str(path), line_start=1, line_end=5)
    state = architect_agent.architect_agent(state)
    assert state.base_hash == file_hash(str(path))


def test_ledger_writes_and_migrates_the_actor_columns():
    import inspect
    import ledger as ledger_mod
    src = inspect.getsource(ledger_mod.write_log)
    assert ":triggered_by" in src and ":approved_by" in src
    joined = " ".join(ledger_mod.MIGRATIONS)
    assert "ADD COLUMN IF NOT EXISTS triggered_by" in joined
    assert "ADD COLUMN IF NOT EXISTS approved_by" in joined
