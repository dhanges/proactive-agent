"""
Block 3 against real Postgres (`make test-integration`): init_ledger creates
proposed_fixes and the actor columns, and an approval writes a ledger row.
"""
import uuid

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


def test_approval_writes_a_real_ledger_row_with_actors(tmp_path, monkeypatch):
    import commit_tool
    import fixes
    import ledger
    from tests.test_review_gate import FIXED, ORIGINAL
    from agent_state import (AgentState, IssueReport, IssueType, TriggerType,
                             ValidationResult)
    from hashing import file_hash

    ledger.init_ledger()
    monkeypatch.setattr(fixes, "engine", ledger.engine)
    monkeypatch.setattr(commit_tool, "set_graph_flags", lambda *a, **k: None)
    monkeypatch.delenv("AUTO_APPLY", raising=False)

    path = tmp_path / f"utils_{uuid.uuid4().hex[:8]}.py"
    path.write_text(ORIGINAL)
    state = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file=str(path),
                       triggered_by="it@example.com")
    state.issue_report = IssueReport(
        goal="g", description="d", issue_type=IssueType.BUG, entities_involved=["average"],
        affected_file=str(path), line_start=1, line_end=5, complexity_before="O(n)")
    state.fix, state.base_hash, state.complexity_after = FIXED, file_hash(str(path)), "O(n)"
    state.validation_result = ValidationResult(passed=True, sandbox_output="ok",
                                               tests_run=1, tests_passed=1)
    commit_tool.commit_tool(state)
    assert path.read_text() == ORIGINAL

    fixes.approve(state.proposal_id, actor="reviewer@example.com")
    assert path.read_text() == FIXED
    with ledger.engine.connect() as conn:
        row = conn.execute(text(
            "SELECT triggered_by, approved_by FROM audit_ledger WHERE affected_file = :f"),
            {"f": str(path)}).one()
        status = conn.execute(text("SELECT status FROM proposed_fixes WHERE id = :i"),
                              {"i": state.proposal_id}).scalar()
    assert tuple(row) == ("it@example.com", "reviewer@example.com")
    assert status == "approved"
