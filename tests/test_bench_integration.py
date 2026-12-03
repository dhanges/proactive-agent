"""`bench --fake` end to end: real Neo4j, Postgres and Docker sandbox, fake LLM."""
import pytest

pytestmark = pytest.mark.integration


def test_bench_fake_detects_and_fixes_every_planted_issue(monkeypatch):
    import bench
    import timings
    from ledger import engine
    monkeypatch.setattr(timings, "engine", engine)  # conftest points it at SQLite

    report = bench.run(fake=True)

    assert report["errors"] == []
    assert len(report["detected"]) == 5 and len(report["fixed"]) == 5
    assert report["false_positives"] == [] and report["decoys_flagged"] == 0
    assert set(report["speedups"]) == {"find_duplicates", "has_pair_with_sum"}
    assert all(x > 1 for x in report["speedups"].values())
    # every executed stage wrote a row: 5 issue runs x 6 stages + 2 analyst-only decoy runs
    assert sum(s["n"] for s in report["stages"].values()) == 5 * 6 + 2
    assert bench.exit_code(report, fake=True) == 0
