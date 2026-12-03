"""
Per-stage pipeline timings. Each executed stage of a run writes one row to
stage_timings: how long it took and, for LLM stages, which model answered,
time to first token and token counts. A stage that runs again on a retry
writes another row with the next attempt number.

    with timings.stage(state.run_id, "architect", attempt=state.retry_count):
        state = architect_agent(state)

llm.complete reports every call to record_llm, which adds it to the stage
running in the current thread (if any).
"""
import contextvars
import time
from contextlib import contextmanager

from sqlalchemy import (Column, DateTime, Float, Integer, MetaData, String, Table, Text,
                        func, insert, select)

STAGES = ("analyst", "architect", "testgen", "validate_baseline", "validate_fixed", "commit")

metadata = MetaData()
stage_timings = Table(
    "stage_timings", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("run_id", String(36), nullable=False, index=True),
    Column("stage", String(20), nullable=False),
    Column("attempt", Integer, nullable=False, default=0),
    Column("duration_ms", Float, nullable=False),
    Column("model", Text),          # provider/model; null for stages without an LLM call
    Column("ttft_ms", Float),       # first call's time to first token
    Column("tokens_in", Integer, nullable=False, default=0),
    Column("tokens_out", Integer, nullable=False, default=0),
)

engine = None  # defaults to the ledger's Postgres engine; tests swap in SQLite

_current = contextvars.ContextVar("pipeline_stage", default=None)


def _engine():
    global engine
    if engine is None:
        from ledger import engine as ledger_engine
        engine = ledger_engine
    return engine


def init_store():
    metadata.create_all(_engine(), tables=[stage_timings])


def record_llm(result):
    """Add one LLM call to the stage running now; no-op outside a stage."""
    acc = _current.get()
    if acc is None:
        return
    if acc["model"] is None:
        acc["model"] = f"{result.provider}/{result.model}"
        acc["ttft_ms"] = result.ttft_ms
    acc["tokens_in"] += result.input_tokens or 0
    acc["tokens_out"] += result.output_tokens or 0


def record(run_id, stage_name, duration_ms, attempt=0, model=None, ttft_ms=None,
           tokens_in=0, tokens_out=0):
    """Write one row. Never raises: losing a timing must not fail a pipeline run."""
    try:
        with _engine().begin() as conn:
            conn.execute(insert(stage_timings).values(
                run_id=run_id, stage=stage_name, attempt=attempt,
                duration_ms=duration_ms, model=model, ttft_ms=ttft_ms,
                tokens_in=tokens_in, tokens_out=tokens_out))
    except Exception as e:
        print(f"  [Timings] could not record {stage_name}: {e}")


@contextmanager
def stage(run_id, stage_name, attempt=0):
    """Time the block and write its row on exit, also when it raises."""
    acc = {"model": None, "ttft_ms": None, "tokens_in": 0, "tokens_out": 0}
    token = _current.set(acc)
    start = time.perf_counter()
    try:
        yield acc
    finally:
        duration = (time.perf_counter() - start) * 1000
        _current.reset(token)
        record(run_id, stage_name, duration, attempt=attempt, **acc)


def percentile(values, p):
    """Linear-interpolated percentile (same as numpy's default); None if empty."""
    data = sorted(values)
    if not data:
        return None
    k = (len(data) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(data) - 1)
    return data[lo] + (data[hi] - data[lo]) * (k - lo)


def stage_stats(run_ids) -> dict:
    """{stage: {n, p50_ms, p95_ms}} over the given runs, in pipeline order."""
    run_ids = list(run_ids)
    if not run_ids:
        return {}
    with _engine().connect() as conn:
        rows = conn.execute(
            select(stage_timings.c.stage, stage_timings.c.duration_ms)
            .where(stage_timings.c.run_id.in_(run_ids))).all()
    by_stage = {}
    for name, ms in rows:
        by_stage.setdefault(name, []).append(ms)
    order = {name: i for i, name in enumerate(STAGES)}
    return {name: {"n": len(ms), "p50_ms": percentile(ms, 50), "p95_ms": percentile(ms, 95)}
            for name, ms in sorted(by_stage.items(), key=lambda kv: order.get(kv[0], 99))}


def token_totals(run_ids) -> dict:
    """{provider/model: {"stages", "tokens_in", "tokens_out"}} over the given runs."""
    run_ids = list(run_ids)
    if not run_ids:
        return {}
    with _engine().connect() as conn:
        rows = conn.execute(
            select(stage_timings.c.model, stage_timings.c.tokens_in, stage_timings.c.tokens_out)
            .where(stage_timings.c.run_id.in_(run_ids), stage_timings.c.model.is_not(None))).all()
    totals = {}
    for model, tin, tout in rows:
        t = totals.setdefault(model, {"stages": 0, "tokens_in": 0, "tokens_out": 0})
        t["stages"] += 1
        t["tokens_in"] += tin or 0
        t["tokens_out"] += tout or 0
    return totals
