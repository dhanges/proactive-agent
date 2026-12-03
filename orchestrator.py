import html
import os
import threading
from collections import OrderedDict
from hashing import file_hash
from agent_state import AgentState, TriggerType, PipelineState
from analyst_agent import analyst_agent
from architect_agent import architect_agent
from validation_agent import validation_agent
from commit_tool import commit_tool, log_failure, log_error
from llm import LLMError
import timings

MAX_RETRIES = 3

_pipeline_running = False
_queue_lock       = threading.Lock()

# Pending runs keyed so repeats collapse into one entry:
#   ("file", realpath)                     — saves of the same file
#   ("prompt", realpath, normalized text)  — the same prompt for the same file
# value: {"file", "prompt", "changed"}
_pipeline_queue = OrderedDict()

# realpath -> file hash at the start of the last run, so a queued run whose
# file is back to an already-analysed state (save, then undo) is dropped
_last_analyzed = {}


def _queue_key(trigger_file, user_prompt):
    path = os.path.realpath(trigger_file)
    if user_prompt:
        return ("prompt", path, " ".join(user_prompt.lower().split()))
    return ("file", path)


def _enqueue(trigger_file, user_prompt, changed_entities, triggered_by=None):
    """Add or merge a pending run. Caller holds _queue_lock."""
    key = _queue_key(trigger_file, user_prompt)
    existing = _pipeline_queue.get(key)
    if existing:
        # merge: a function changed in an earlier save must still be analysed
        if existing["changed"] is None or changed_entities is None:
            existing["changed"] = None
        else:
            existing["changed"] = sorted(set(existing["changed"]) | set(changed_entities))
        if triggered_by:
            existing["triggered_by"] = triggered_by  # the latest trigger owns the run
        return False
    _pipeline_queue[key] = {"file": trigger_file, "prompt": user_prompt,
                            "changed": changed_entities, "triggered_by": triggered_by}
    return True


def _next_runnable():
    """Pop the next queued run that still has work to do. Caller holds _queue_lock."""
    while _pipeline_queue:
        key, item = _pipeline_queue.popitem(last=False)
        path = key[1]
        if not os.path.exists(path):
            continue
        if key[0] == "file" and file_hash(path) == _last_analyzed.get(path):
            continue
        return item
    return None


def _add_feed(tag: str, msg: str):
    """Safe feed message — never crashes pipeline if api not importable."""
    try:
        from api import add_feed_message
        add_feed_message(tag, msg)
    except ImportError:
        pass


def run_pipeline(trigger_file: str, user_prompt: str = None,
                 changed_entities: list = None, triggered_by: str = None):
    """
    Main pipeline coordinator.
    Called by watcher on every file save, or by /api/prompt.

    If a pipeline is already running, the request is queued and
    executed automatically when the current run finishes.
    """
    global _pipeline_running

    # Queue guard — if busy, add to (or merge into) the queue and return
    with _queue_lock:
        if _pipeline_running:
            added = _enqueue(trigger_file, user_prompt, changed_entities, triggered_by)
            _add_feed('warn',
                f'pipeline busy — '
                f'<strong>{os.path.basename(trigger_file)}</strong> '
                f'{"queued" if added else "merged into queued run"} '
                f'({len(_pipeline_queue)} waiting)')
            return None
        _pipeline_running = True
        _last_analyzed[os.path.realpath(trigger_file)] = file_hash(trigger_file)

    state = None
    stage = "start"

    try:
        print(f"\n{'='*50}")
        print(f"[Pipeline] Starting for: {trigger_file}")
        print(f"{'='*50}")

        trigger_type = (TriggerType.USER_PROMPT
                        if user_prompt else TriggerType.FILE_WATCH)

        state = AgentState(
            trigger_type=trigger_type,
            trigger_file=trigger_file,
            user_prompt=user_prompt,
            changed_entities=changed_entities,
            triggered_by=triggered_by,
        )

        # Analyst identifies one issue
        stage = "analyst"
        with timings.stage(state.run_id, "analyst"):
            state = analyst_agent(state)

        if not state.issue_report:
            print(f"\n[Pipeline] No issues found. Nothing to do.")
            _add_feed('info', 'no issues found — codebase looks clean')
            return state

        # Architect + Validator retry loop
        while state.retry_count < MAX_RETRIES:

            stage = "architect"
            with timings.stage(state.run_id, "architect", attempt=state.retry_count):
                state = architect_agent(state)

            if not state.fix:
                print(f"\n[Pipeline] Architect failed to generate fix.")
                state.retry_count += 1
                continue

            # generate tests only on first attempt — reused on retries
            if state.retry_count == 0:
                from test_generator import generate_tests_for_file
                stage = "testgen"
                with timings.stage(state.run_id, "testgen"):
                    generate_tests_for_file(state.issue_report.affected_file)

            stage = "validate"
            state = validation_agent(state)

            if state.validation_result.passed:
                stage = "commit"
                with timings.stage(state.run_id, "commit", attempt=state.retry_count):
                    commit_tool(state)

                entities  = ', '.join(state.issue_report.entities_involved)
                cx_before = state.issue_report.complexity_before or 'bug'
                cx_after  = state.complexity_after or 'fixed'
                if state.proposal_id:
                    _add_feed('pass',
                        f'<strong>{entities}</strong> — {cx_before} → {cx_after} — '
                        f'proposal #{state.proposal_id} pending review')
                    print(f"\n[Pipeline] SUCCESS. Proposal #{state.proposal_id} pending review.")
                else:
                    _add_feed('pass',
                        f'<strong>{entities}</strong> — {cx_before} → {cx_after}')
                    print(f"\n[Pipeline] SUCCESS. Fix committed.")
                print(f"[Pipeline] {state.issue_report.complexity_before}"
                      f" → {state.complexity_after}")
                return state

            state.retry_count += 1
            print(f"\n[Pipeline] Validation failed. "
                  f"Retry {state.retry_count}/{MAX_RETRIES}...")

    except LLMError as e:
        # auth, rate limit, network or budget: fail this run cleanly, keep the
        # queue moving (the finally below still starts the next queued run)
        print(f"\n[Pipeline] FAILED in {stage}: {e}")
        log_error(state, stage, e)
        _add_feed('fail',
            f'<strong>{os.path.basename(trigger_file)}</strong> — '
            f'LLM error in {stage}: {html.escape(str(e))}')
        return state

    finally:
        # Release the running flag and pick the next item atomically, so a
        # concurrent trigger can't slip in between
        with _queue_lock:
            _pipeline_running = False
            next_item = _next_runnable()
            if next_item and _pipeline_queue:
                _add_feed('info', f'{len(_pipeline_queue)} item(s) still queued')

        if next_item:
            _add_feed('info',
                f'running queued: '
                f'<strong>{os.path.basename(next_item["file"])}</strong>')
            threading.Thread(
                target=run_pipeline,
                args=(next_item["file"], next_item["prompt"], next_item["changed"],
                      next_item.get("triggered_by")),
                daemon=True
            ).start()

    # Reaches here only if retry loop exhausted
    if state and state.issue_report:
        log_failure(state)
        entities = ', '.join(state.issue_report.entities_involved)
        _add_feed('fail',
            f'<strong>{entities}</strong> — '
            f'failed after {state.retry_count} retries')
        print(f"\n[Pipeline] FAILED after {MAX_RETRIES} retries.")
    return state
    