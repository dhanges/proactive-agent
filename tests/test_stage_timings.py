"""Per-stage timings: one stage_timings row per executed pipeline stage."""
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

import llm
import orchestrator
import test_generator
import timings
import validation_agent
from agent_state import AgentState, IssueReport, IssueType, TriggerType

COLUMNS = {"run_id", "stage", "duration_ms", "model", "ttft_ms", "tokens_in", "tokens_out"}


@pytest.fixture
def store(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    monkeypatch.setattr(timings, "engine", engine)
    timings.init_store()
    return engine


def rows(engine, run_id=None):
    query = select(timings.stage_timings).order_by(timings.stage_timings.c.id)
    if run_id:
        query = query.where(timings.stage_timings.c.run_id == run_id)
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(query)]


def test_table_has_the_spec_columns(store):
    assert COLUMNS <= set(timings.stage_timings.c.keys())


def test_stage_without_llm_call_writes_a_row_with_no_model(store):
    with timings.stage("run-1", "validate_baseline"):
        pass
    [row] = rows(store)
    assert row["run_id"] == "run-1"
    assert row["stage"] == "validate_baseline"
    assert row["duration_ms"] >= 0
    assert row["model"] is None and row["tokens_in"] == 0 and row["tokens_out"] == 0


def test_llm_calls_inside_a_stage_are_attributed_to_it(store, monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", "fake:canned")
    with timings.stage("run-1", "analyst"):
        first = llm.complete("analyst", "one two three")
        second = llm.complete("analyst", "four five")
    [row] = rows(store)
    assert row["model"] == "fake/canned"
    assert row["tokens_in"] == first.input_tokens + second.input_tokens
    assert row["tokens_out"] == first.output_tokens + second.output_tokens
    assert row["ttft_ms"] == 0.0


def test_llm_call_outside_any_stage_writes_nothing(store, monkeypatch):
    monkeypatch.setenv("MODEL_ANALYST", "fake:canned")
    llm.complete("analyst", "prompt")
    assert rows(store) == []


def test_a_failing_stage_is_still_timed_and_the_error_propagates(store):
    with pytest.raises(ValueError):
        with timings.stage("run-1", "architect"):
            raise ValueError("boom")
    assert [r["stage"] for r in rows(store)] == ["architect"]


def test_a_storage_error_never_breaks_the_pipeline(monkeypatch):
    broken = create_engine("sqlite:////nonexistent-dir/x.db")
    monkeypatch.setattr(timings, "engine", broken)
    with timings.stage("run-1", "commit"):
        pass  # no exception


def test_percentiles():
    assert timings.percentile([], 50) is None
    assert timings.percentile([7], 95) == 7
    assert timings.percentile([1, 2, 3, 4], 50) == 2.5
    assert timings.percentile(list(range(1, 101)), 95) == pytest.approx(95.05)


def test_stage_stats_summarises_only_the_given_runs(store):
    for run_id, ms in (("a", 10), ("a", 30), ("b", 20), ("other", 999)):
        timings.record(run_id, "analyst", ms)
    timings.record("a", "commit", 5)
    stats = timings.stage_stats(["a", "b"])
    assert stats["analyst"] == {"n": 3, "p50_ms": 20, "p95_ms": pytest.approx(29)}
    assert stats["commit"]["n"] == 1
    assert list(stats) == ["analyst", "commit"]  # pipeline order


# ── through the real orchestrator ────────────────────────────────────────

@pytest.fixture
def pipeline(monkeypatch, tmp_path, store):
    """run_pipeline with the agents faked but the real stage wiring."""
    orchestrator._pipeline_queue.clear()
    orchestrator._last_analyzed.clear()
    monkeypatch.setattr(orchestrator, "_pipeline_running", False)
    monkeypatch.setattr(orchestrator, "_add_feed", lambda *a: None)
    monkeypatch.setenv("MODEL_ANALYST", "fake:canned")

    source = tmp_path / "m.py"
    source.write_text("def f():\n    return 1\n")
    test_file = tmp_path / "test_m.py"
    test_file.write_text("def test_f():\n    pass\n")

    outcome = {"passes": [True]}

    def analyst(state):
        llm.complete("analyst", "prompt")
        state.issue_report = IssueReport(
            goal="g", description="d", issue_type=IssueType.BUG, entities_involved=["f"],
            affected_file=str(source), line_start=1, line_end=2)
        return state

    def architect(state):
        state.fix = "def f():\n    return 2\n"
        return state

    def sandbox_run(package, rel, timeout=None):
        passed = outcome["passes"].pop(0) if outcome["passes"] else True
        return {"passed": passed, "output": "", "error": None, "timed_out": False,
                "tests_run": 1, "tests_passed": int(passed),
                "passing_tests": {"test_f"} if passed else set(),
                "failing_tests": set() if passed else {"test_f"},
                "collection_error": False}

    monkeypatch.setattr(orchestrator, "analyst_agent", analyst)
    monkeypatch.setattr(orchestrator, "architect_agent", architect)
    monkeypatch.setattr(test_generator, "generate_tests_for_file", lambda fp: str(test_file))
    monkeypatch.setattr(validation_agent, "get_test_file", lambda fp: str(test_file))
    monkeypatch.setattr(validation_agent.sandbox, "build_package",
                        lambda *a, **k: (str(tmp_path), "test_m.py"))
    monkeypatch.setattr(validation_agent, "run_tests_in_sandbox", sandbox_run)
    monkeypatch.setattr(orchestrator, "commit_tool", lambda state: state)
    monkeypatch.setattr(orchestrator, "log_failure", lambda state: None)
    return source, outcome


def test_successful_run_writes_one_row_per_stage(pipeline, store):
    source, _ = pipeline
    state = orchestrator.run_pipeline(str(source))
    assert state.run_id
    stages = [r["stage"] for r in rows(store, state.run_id)]
    assert stages == ["analyst", "architect", "testgen",
                      "validate_baseline", "validate_fixed", "commit"]
    analyst_row = rows(store, state.run_id)[0]
    assert analyst_row["model"] == "fake/canned"


def test_run_that_finds_nothing_writes_only_the_analyst_row(pipeline, store, monkeypatch):
    source, _ = pipeline
    monkeypatch.setattr(orchestrator, "analyst_agent", lambda state: state)
    state = orchestrator.run_pipeline(str(source))
    assert [r["stage"] for r in rows(store, state.run_id)] == ["analyst"]


def test_retried_stages_get_one_row_per_attempt(pipeline, store):
    source, outcome = pipeline
    # baseline passes, first fixed run regresses, then baseline + fixed pass
    outcome["passes"] = [True, False, True, True]
    state = orchestrator.run_pipeline(str(source))
    got = [(r["stage"], r["attempt"]) for r in rows(store, state.run_id)]
    assert got == [("analyst", 0), ("architect", 0), ("testgen", 0),
                   ("validate_baseline", 0), ("validate_fixed", 0),
                   ("architect", 1), ("validate_baseline", 1), ("validate_fixed", 1),
                   ("commit", 1)]


def test_each_run_gets_its_own_run_id():
    a = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file="x.py")
    b = AgentState(trigger_type=TriggerType.FILE_WATCH, trigger_file="x.py")
    assert a.run_id and b.run_id and a.run_id != b.run_id



def test_token_totals_by_model(store):
    timings.record("a", "analyst", 5, model="openai/gpt-4o", tokens_in=100, tokens_out=10)
    timings.record("a", "testgen", 5, model="openai/gpt-4.1", tokens_in=50, tokens_out=40)
    timings.record("a", "architect", 5, model="openai/gpt-4o", tokens_in=200, tokens_out=20)
    timings.record("a", "commit", 5)
    timings.record("other", "analyst", 5, model="openai/gpt-4o", tokens_in=999, tokens_out=9)
    assert timings.token_totals(["a"]) == {
        "openai/gpt-4o": {"stages": 2, "tokens_in": 300, "tokens_out": 30},
        "openai/gpt-4.1": {"stages": 1, "tokens_in": 50, "tokens_out": 40}}
