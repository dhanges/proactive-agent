import pytest
from sql_guard import validate_select, UnsafeQuery

ALLOWED = [
    "SELECT * FROM audit_ledger ORDER BY timestamp DESC",
    "SELECT issue_type, count(*) FROM audit_ledger GROUP BY 1",
    "WITH r AS (SELECT * FROM audit_ledger) SELECT * FROM r",
    "SELECT * FROM audit_ledger WHERE improvement LIKE '%O(n)%'",
]

BLOCKED = [
    "SELECT 1; DROP TABLE audit_ledger",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT * FROM pg_shadow",
    "SELECT * FROM information_schema.tables",
    "WITH d AS (DELETE FROM audit_ledger RETURNING *) SELECT * FROM d",
    "SELECT * INTO evil FROM audit_ledger",
    "DELETE FROM audit_ledger",
    "SELECT pg_sleep(100)",
    "SELECT * FROM audit_ledger FOR UPDATE",
    "COPY audit_ledger TO '/tmp/x'",
    "UPDATE audit_ledger SET validation_passed = true",
]


@pytest.mark.parametrize("query", ALLOWED)
def test_allows_plain_selects(query):
    assert validate_select(query)


@pytest.mark.parametrize("query", BLOCKED)
def test_blocks_unsafe_queries(query):
    with pytest.raises(UnsafeQuery):
        validate_select(query)


def test_stage_timings_is_queryable():
    validate_select("SELECT stage, avg(duration_ms) FROM stage_timings GROUP BY stage")
