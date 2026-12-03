"""
Review gate. A validated fix becomes a `pending` row in proposed_fixes and
nothing is written to disk until someone approves it. Approval re-checks
that the file is still exactly what the fix was computed from, then writes
through the normal atomic commit path and records the ledger row.
"""
import json
from datetime import datetime, timezone

from sqlalchemy import (Column, DateTime, Integer, MetaData, String, Table, Text,
                        func, insert, select, update)

from hashing import content_hash, file_hash

STATUSES = ("pending", "approved", "rejected", "stale")
STALE_REASON = "file changed on disk since the proposal was made"

metadata = MetaData()
proposed_fixes = Table(
    "proposed_fixes", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("status", String(10), nullable=False, default="pending"),
    # what and where
    Column("affected_file", Text, nullable=False),
    Column("entity", Text, nullable=False),          # comma-separated entity names
    Column("entities", Text, nullable=False),        # JSON list, for the ledger
    Column("issue_type", String(20), nullable=False),
    Column("issue_description", Text),
    Column("line_start", Integer),
    Column("line_end", Integer),
    # the fix
    Column("diff", Text, nullable=False),
    Column("new_content", Text, nullable=False),
    Column("new_content_hash", String(64), nullable=False),
    Column("base_hash", String(64)),                 # file hash the fix was computed from
    Column("complexity_before", String(20)),
    Column("complexity_after", String(20)),
    Column("improvement", Text),
    # validation
    Column("tests_run", Integer, default=0),
    Column("tests_passed", Integer, default=0),
    Column("sandbox_output", Text),
    Column("retry_count", Integer, default=0),
    # trigger and decision
    Column("trigger_type", String(20)),
    Column("trigger_file", Text),
    Column("user_prompt", Text),
    Column("triggered_by", Text, nullable=False),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("reason", Text),
)

engine = None  # defaults to the ledger's Postgres engine; tests swap in SQLite


class ProposalNotFound(LookupError):
    pass


class ProposalConflict(RuntimeError):
    """The proposal can't be decided (maps to HTTP 409)."""


class NotPending(ProposalConflict):
    pass


class StaleProposal(ProposalConflict):
    pass


def _engine():
    global engine
    if engine is None:
        from ledger import engine as ledger_engine
        engine = ledger_engine
    return engine


def init_store():
    metadata.create_all(_engine(), tables=[proposed_fixes])


def _row(r) -> dict:
    return dict(r._mapping) if r is not None else None


def create(state) -> int:
    """Store a validated fix as a pending proposal. Returns its id."""
    issue, result = state.issue_report, state.validation_result
    values = {
        "status": "pending",
        "affected_file": issue.affected_file,
        "entity": ", ".join(issue.entities_involved),
        "entities": json.dumps(issue.entities_involved),
        "issue_type": issue.issue_type.value,
        "issue_description": issue.description,
        "line_start": issue.line_start,
        "line_end": issue.line_end,
        "diff": getattr(state, "_diff", "") or "",
        "new_content": state.fix,
        "new_content_hash": content_hash(state.fix),
        "base_hash": state.base_hash,
        "complexity_before": issue.complexity_before,
        "complexity_after": state.complexity_after,
        "improvement": getattr(state, "_improvement", "") or "",
        "tests_run": result.tests_run if result else 0,
        "tests_passed": result.tests_passed if result else 0,
        "sandbox_output": result.sandbox_output if result else None,
        "retry_count": state.retry_count,
        "trigger_type": state.trigger_type.value,
        "trigger_file": state.trigger_file,
        "user_prompt": state.user_prompt,
        "triggered_by": (state.triggered_by or "").strip() or "unknown",
    }
    with _engine().begin() as conn:
        return conn.execute(insert(proposed_fixes).values(**values)).inserted_primary_key[0]


def get(proposal_id: int) -> dict:
    with _engine().connect() as conn:
        return _row(conn.execute(
            select(proposed_fixes).where(proposed_fixes.c.id == proposal_id)).first())


def list_proposals(status: str = None, limit: int = 100) -> list:
    query = select(proposed_fixes).order_by(proposed_fixes.c.id.desc()).limit(limit)
    if status:
        query = query.where(proposed_fixes.c.status == status)
    with _engine().connect() as conn:
        return [_row(r) for r in conn.execute(query)]


def _decide(proposal_id: int, status: str, actor: str, reason: str = None) -> dict:
    """Move a pending proposal to a final status; the WHERE makes it race-safe."""
    with _engine().begin() as conn:
        changed = conn.execute(
            update(proposed_fixes)
            .where(proposed_fixes.c.id == proposal_id, proposed_fixes.c.status == "pending")
            .values(status=status, decided_by=actor, decided_at=datetime.now(timezone.utc),
                    reason=reason)).rowcount
    if not changed:
        raise NotPending(f"proposal {proposal_id} is no longer pending")
    return get(proposal_id)


def _load_pending(proposal_id: int) -> dict:
    p = get(proposal_id)
    if p is None:
        raise ProposalNotFound(f"no proposal {proposal_id}")
    if p["status"] != "pending":
        raise NotPending(f"proposal {proposal_id} is {p['status']}, not pending")
    return p


def approve(proposal_id: int, actor: str) -> dict:
    """
    Write the fix to disk (atomic, watcher pre-registered), record the ledger
    row with approved_by, update the graph, mark approved. Refuses with
    StaleProposal (and marks it stale) if the file changed since the proposal.
    """
    import commit_tool

    p = _load_pending(proposal_id)
    if file_hash(p["affected_file"]) != p["base_hash"]:
        _decide(proposal_id, "stale", actor, STALE_REASON)
        raise StaleProposal(f"proposal {proposal_id}: {STALE_REASON}")

    commit_tool.apply_fix_to_disk(p["affected_file"], p["new_content"])
    entities = json.loads(p["entities"])
    commit_tool.write_log({
        "trigger_type": p["trigger_type"],
        "trigger_file": p["trigger_file"],
        "user_prompt": p["user_prompt"],
        "issue_type": p["issue_type"],
        "issue_description": p["issue_description"],
        "affected_file": p["affected_file"],
        "line_start": p["line_start"],
        "line_end": p["line_end"],
        "diff": p["diff"],
        "entities_changed": p["entities"],
        "complexity_before": p["complexity_before"],
        "complexity_after": p["complexity_after"],
        "improvement": p["improvement"],
        "validation_passed": True,
        "sandbox_output": p["sandbox_output"],
        "tests_run": p["tests_run"],
        "tests_passed": p["tests_passed"],
        "retry_count": p["retry_count"],
        "triggered_by": p["triggered_by"],
        "approved_by": actor,
    })
    decided = _decide(proposal_id, "approved", actor)
    # after the decision: a graph error must not leave a written file pending
    commit_tool.set_graph_flags(p["affected_file"], entities, False, p["complexity_after"])
    return decided


def reject(proposal_id: int, actor: str, reason: str = None) -> dict:
    """Leave the file alone, record who rejected it and why."""
    import commit_tool

    p = _load_pending(proposal_id)
    decided = _decide(proposal_id, "rejected", actor, (reason or "").strip() or None)
    commit_tool.set_graph_flags(p["affected_file"], json.loads(p["entities"]), False)
    return decided
