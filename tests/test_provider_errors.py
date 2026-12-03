"""Provider errors (auth, rate limit, network, budget) fail a pipeline run cleanly."""
import pytest

import commit_tool
import llm
import orchestrator
import test_generator
from agent_state import IssueReport, IssueType, PipelineState


@pytest.fixture
def raising_set(tmp_path, monkeypatch):
    """A fake fixture set whose `#raise:` fixtures simulate a provider failure."""
    folder = tmp_path / "broken"
    folder.mkdir()
    (folder / "analyst.txt").write_text("#raise: AuthenticationError: invalid api key\n")
    (folder / "architect.txt").write_text("#raise: RateLimitError: rate limited\n")
    monkeypatch.setenv("FAKE_LLM_DIR", str(tmp_path))
    return "fake:broken"


# ── llm layer ────────────────────────────────────────────────────────────

def test_adapter_failure_becomes_a_provider_error_naming_the_model(raising_set, monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", raising_set)
    with pytest.raises(llm.ProviderError) as e:
        llm.complete("analyst", "prompt")
    assert "fake/broken" in str(e.value)
    assert "invalid api key" in str(e.value)
    assert isinstance(e.value, llm.LLMError)


def test_budget_exhaustion_is_an_llm_error(monkeypatch):
    assert issubclass(llm.BudgetExceeded, llm.LLMError)


def test_missing_fake_fixture_is_still_loud(monkeypatch):
    # a test bug, not a provider outage: must not be turned into a clean failure
    monkeypatch.setenv("MODEL_JUDGE", "fake:canned")
    with pytest.raises(llm.FakeFixtureMissing):
        llm.complete("judge", "prompt")


# ── pipeline ─────────────────────────────────────────────────────────────

@pytest.fixture
def pipeline(monkeypatch, tmp_path):
    orchestrator._pipeline_queue.clear()
    orchestrator._last_analyzed.clear()
    monkeypatch.setattr(orchestrator, "_pipeline_running", False)
    feed = []
    monkeypatch.setattr(orchestrator, "_add_feed", lambda tag, msg: feed.append((tag, msg)))
    rows = []
    monkeypatch.setattr(commit_tool, "write_log", lambda entry: rows.append(dict(entry)))
    flags = []
    monkeypatch.setattr(commit_tool, "set_graph_flags",
                        lambda fp, entities, is_buggy, complexity=None:
                        flags.append((fp, tuple(entities), is_buggy)))
    started = []

    class FakeThread:
        def __init__(self, target, args, daemon):
            started.append(args)

        def start(self):
            pass

    monkeypatch.setattr(orchestrator.threading, "Thread", FakeThread)
    source = tmp_path / "m.py"
    source.write_text("def f():\n    return 1\n")
    return {"source": str(source), "feed": feed, "rows": rows, "flags": flags,
            "started": started}


def llm_analyst(state):
    llm.complete("analyst", "prompt")
    return state


def flagging_analyst(path):
    def analyst(state):
        state.issue_report = IssueReport(
            goal="g", description="slow", issue_type=IssueType.COMPLEXITY,
            entities_involved=["f"], affected_file=path, line_start=1, line_end=2,
            complexity_before="O(n^2)")
        return state
    return analyst


def llm_architect(state):
    llm.complete("architect", "prompt")
    return state


def test_provider_error_in_the_analyst_fails_the_run_cleanly(pipeline, raising_set,
                                                             monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", raising_set)
    monkeypatch.setattr(orchestrator, "analyst_agent", llm_analyst)

    state = orchestrator.run_pipeline(pipeline["source"], triggered_by="dev@example.com")

    assert state.state == PipelineState.FAILED
    assert "invalid api key" in state.error
    [row] = pipeline["rows"]
    assert row["validation_passed"] is False
    assert row["issue_type"] == "error"
    assert row["affected_file"] == pipeline["source"]
    assert "analyst" in row["improvement"]
    assert "invalid api key" in row["error_message"]
    assert row["triggered_by"] == "dev@example.com" and row["approved_by"] is None
    assert any(tag == "fail" and "invalid api key" in msg for tag, msg in pipeline["feed"])


def test_provider_error_in_the_architect_records_the_issue(pipeline, raising_set,
                                                           monkeypatch):
    monkeypatch.setenv("MODEL_ARCHITECT", raising_set)
    monkeypatch.setattr(orchestrator, "analyst_agent", flagging_analyst(pipeline["source"]))
    monkeypatch.setattr(orchestrator, "architect_agent", llm_architect)

    state = orchestrator.run_pipeline(pipeline["source"])

    assert state.state == PipelineState.FAILED
    [row] = pipeline["rows"]
    assert row["issue_type"] == "complexity"
    assert row["issue_description"] == "slow"
    assert "architect" in row["improvement"] and "rate limited" in row["error_message"]
    # the analyst flagged it; a failed run must not leave it flagged forever
    assert pipeline["flags"] == [(pipeline["source"], ("f",), False)]


def test_provider_error_in_test_generation(pipeline, raising_set, monkeypatch):
    def broken_testgen(path):
        raise llm.ProviderError("openai/gpt-4.1: APIConnectionError: connection reset")
    monkeypatch.setattr(orchestrator, "analyst_agent", flagging_analyst(pipeline["source"]))
    monkeypatch.setattr(orchestrator, "architect_agent",
                        lambda state: setattr(state, "fix", "def f():\n    return 2\n") or state)
    monkeypatch.setattr(test_generator, "generate_tests_for_file", broken_testgen)

    state = orchestrator.run_pipeline(pipeline["source"])

    assert state.state == PipelineState.FAILED
    assert "testgen" in pipeline["rows"][0]["improvement"]


def test_the_queue_continues_after_a_provider_error(pipeline, raising_set, monkeypatch,
                                                    tmp_path):
    monkeypatch.setenv("MODEL_ANALYST", raising_set)
    monkeypatch.setattr(orchestrator, "analyst_agent", llm_analyst)
    other = tmp_path / "other.py"
    other.write_text("def g():\n    pass\n")
    with orchestrator._queue_lock:
        orchestrator._enqueue(str(other), None, None, "dev@example.com")

    orchestrator.run_pipeline(pipeline["source"])

    assert pipeline["started"] == [(str(other), None, None, "dev@example.com")]
    assert orchestrator._pipeline_running is False


def test_a_ledger_outage_while_logging_the_error_does_not_crash(pipeline, raising_set,
                                                                monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", raising_set)
    monkeypatch.setattr(orchestrator, "analyst_agent", llm_analyst)

    def down(entry):
        raise ConnectionError("postgres down")
    monkeypatch.setattr(commit_tool, "write_log", down)

    state = orchestrator.run_pipeline(pipeline["source"])
    assert state.state == PipelineState.FAILED


def test_other_exceptions_still_propagate(pipeline, monkeypatch):
    def bug(state):
        raise KeyError("a real bug")
    monkeypatch.setattr(orchestrator, "analyst_agent", bug)
    with pytest.raises(KeyError):
        orchestrator.run_pipeline(pipeline["source"])
    assert orchestrator._pipeline_running is False
