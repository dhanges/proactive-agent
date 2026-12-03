import json
import os
import tempfile
from fsutil import match_owner
from ledger import write_log
from agent_state import AgentState, PipelineState


def apply_fix_to_disk(filepath: str, new_content: str):
    """
    Atomically write the validated fix to the real file on disk.
    The expected hash is registered first, so the watcher recognises this
    write as the agent's own and does not re-trigger the pipeline.
    Refuses content that isn't valid Python, so a validator bug can never
    leave a broken source file on disk.
    """
    import ast
    try:
        ast.parse(new_content, filename=filepath)
    except SyntaxError as e:
        raise ValueError(f"refusing to write {filepath}: fix is not valid Python "
                         f"({e.msg}, line {e.lineno})") from e

    from watcher import mark_committed
    mark_committed(filepath, new_content)

    directory = os.path.dirname(os.path.abspath(filepath))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".proactive-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_content)
        if os.path.exists(filepath):
            os.chmod(tmp_path, os.stat(filepath).st_mode)
            match_owner(tmp_path, filepath)
        os.replace(tmp_path, filepath)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    print(f"  [Commit] Fix applied to: {filepath}")


def auto_apply_enabled() -> bool:
    """AUTO_APPLY=true restores writing validated fixes straight to disk."""
    return os.getenv("AUTO_APPLY", "false").strip().lower() in ("1", "true", "yes")


def set_graph_flags(filepath: str, entities: list, is_buggy: bool, complexity: str = None):
    """Set is_buggy (and, if given, complexity) on the entities' graph nodes."""
    from db import get_driver
    with get_driver().session() as session:
        for entity in entities:
            if complexity is None:
                session.run("""
                    MATCH (n) WHERE n.name = $name AND n.file = $file
                    SET n.is_buggy = $is_buggy
                """, name=entity, file=filepath, is_buggy=is_buggy)
            else:
                session.run("""
                    MATCH (n) WHERE n.name = $name AND n.file = $file
                    SET n.is_buggy = $is_buggy, n.complexity = $complexity
                """, name=entity, file=filepath, is_buggy=is_buggy, complexity=complexity)


def commit_tool(state: AgentState):
    """
    Called by orchestrator when validation passes.

    Default: store the fix as a pending proposal in proposed_fixes. Nothing
    is written to disk; approving it (fixes.approve) writes the file and the
    ledger row.

    AUTO_APPLY=true: write the fix to disk, record the ledger row (approved_by
    "auto-apply"), and update the graph, as before the review gate existed.
    """
    print(f"\n[Commit] Recording validated fix...")
    state.state = PipelineState.COMMITTING
    issue  = state.issue_report
    result = state.validation_result

    if not auto_apply_enabled():
        import fixes
        state.proposal_id = fixes.create(state)
        print(f"  [Commit] Proposal #{state.proposal_id} pending review — "
              f"{issue.affected_file} left unchanged.")
        state.state = PipelineState.DONE
        return state

    entry = {
        "trigger_type":      state.trigger_type.value,
        "trigger_file":      state.trigger_file,
        "user_prompt":       state.user_prompt,
        "issue_type":        issue.issue_type.value,
        "issue_description": issue.description,
        "affected_file":     issue.affected_file,
        "line_start":        issue.line_start,
        "line_end":          issue.line_end,
        "diff":              getattr(state, '_diff', ''),
        "entities_changed":  json.dumps(issue.entities_involved),
        "complexity_before": issue.complexity_before,
        "complexity_after":  state.complexity_after,
        "improvement":       getattr(state, '_improvement', ''),
        "validation_passed": result.passed,
        "sandbox_output":    result.sandbox_output,
        "tests_run":         result.tests_run,
        "tests_passed":      result.tests_passed,
        "retry_count":       state.retry_count,
        "triggered_by":      state.triggered_by,
        "approved_by":       "auto-apply",
    }

    # apply first: the ledger must only record fixes that actually landed
    apply_fix_to_disk(issue.affected_file, state.fix)

    write_log(entry)
    print(f"  [Commit] Audit entry written to Postgres.")

    set_graph_flags(issue.affected_file, issue.entities_involved, False, state.complexity_after)
    print(f"  [Commit] Neo4j nodes updated.")
    print(f"  [Commit] Done. {issue.complexity_before} → {state.complexity_after}")

    state.state = PipelineState.DONE
    return state


def log_failure(state: AgentState):
    """
    Called by orchestrator when max retries reached.
    Logs the failed run to the audit ledger.
    """
    print(f"\n[Commit] Logging failed run...")

    issue = state.issue_report
    if not issue:
        return

    entry = {
        "trigger_type":      state.trigger_type.value,
        "trigger_file":      state.trigger_file,
        "user_prompt":       state.user_prompt,
        "issue_type":        issue.issue_type.value,
        "issue_description": issue.description,
        "affected_file":     issue.affected_file,
        "line_start":        issue.line_start,
        "line_end":          issue.line_end,
        "diff":              "",
        "entities_changed":  json.dumps(issue.entities_involved),
        "complexity_before": issue.complexity_before,
        "complexity_after":  None,
        "improvement":       "FAILED — max retries reached",
        "validation_passed": False,
        "sandbox_output":    state.validation_result.sandbox_output
                             if state.validation_result else None,
        "error_message":     state.validation_result.error_message
                             if state.validation_result else None,
        "tests_run":         state.validation_result.tests_run
                             if state.validation_result else 0,
        "tests_passed":      state.validation_result.tests_passed
                             if state.validation_result else 0,
        "retry_count":       state.retry_count,
        "triggered_by":      state.triggered_by,
        "approved_by":       None,
    }

    write_log(entry)
    set_graph_flags(issue.affected_file, issue.entities_involved, False)
    print(f"  [Commit] Cleared is_buggy flags after failure.")
    state.state = PipelineState.FAILED
    print(f"  [Commit] Failed run logged.")


def log_error(state: AgentState, stage: str, error: Exception):
    """
    Record a run that stopped on an LLM provider error (auth, rate limit,
    network, budget): a failed ledger row with the error, and the analyst's
    is_buggy flags cleared. Never raises, so the queue keeps moving.
    """
    issue = state.issue_report
    entry = {
        "trigger_type":      state.trigger_type.value,
        "trigger_file":      state.trigger_file,
        "user_prompt":       state.user_prompt,
        "issue_type":        issue.issue_type.value if issue else "error",
        "issue_description": issue.description if issue else f"LLM call failed in {stage}",
        "affected_file":     issue.affected_file if issue else state.trigger_file,
        "line_start":        issue.line_start if issue else None,
        "line_end":          issue.line_end if issue else None,
        "diff":              "",
        "entities_changed":  json.dumps(issue.entities_involved if issue else []),
        "complexity_before": issue.complexity_before if issue else None,
        "complexity_after":  None,
        "improvement":       f"FAILED — LLM provider error in {stage}",
        "validation_passed": False,
        "sandbox_output":    None,
        "error_message":     str(error),
        "tests_run":         0,
        "tests_passed":      0,
        "retry_count":       state.retry_count,
        "triggered_by":      state.triggered_by,
        "approved_by":       None,
    }
    try:
        write_log(entry)
    except Exception as e:
        print(f"  [Commit] Could not write the failed run to the ledger: {e}")
    if issue:
        try:
            set_graph_flags(issue.affected_file, issue.entities_involved, False)
        except Exception as e:
            print(f"  [Commit] Could not clear is_buggy flags: {e}")
    state.error = str(error)
    state.state = PipelineState.FAILED
