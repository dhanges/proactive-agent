"""
Guardrail G2: the /api/sql console. The old startswith("SELECT") check let
"SELECT 1; DROP TABLE audit_ledger" and pg_read_file() through. Queries are
now parsed, restricted to a single read-only SELECT over allow-listed
tables, and executed in a READ ONLY transaction with a timeout and row cap.
"""
import sqlglot
from sqlglot import exp

ALLOWED_TABLES = {"audit_ledger", "proposed_fixes", "stage_timings"}
MAX_ROWS = 1000
STATEMENT_TIMEOUT_MS = 5000

# functions that read files, sleep, or reach outside the ledger
BLOCKED_FUNCTIONS = {
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file",
    "lo_import", "lo_export", "pg_sleep", "dblink", "dblink_exec",
    "copy", "set_config", "pg_terminate_backend", "pg_cancel_backend",
    "current_setting", "query_to_xml", "pg_reload_conf",
}


class UnsafeQuery(ValueError):
    pass


def validate_select(query: str) -> str:
    """Return the query if it is a single safe SELECT, else raise UnsafeQuery."""
    try:
        statements = [s for s in sqlglot.parse(query, read="postgres") if s]
    except sqlglot.errors.ParseError as e:
        raise UnsafeQuery(f"could not parse query: {e}")

    if len(statements) != 1:
        raise UnsafeQuery("exactly one statement is allowed")
    stmt = statements[0]
    if not isinstance(stmt, (exp.Select, exp.Union, exp.Except, exp.Intersect)):
        raise UnsafeQuery("only SELECT queries are allowed")

    # data-modifying CTEs, SELECT INTO, locking clauses
    for node_type in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create,
                      exp.Alter, exp.Command, exp.Into, exp.Lock):
        if stmt.find(node_type):
            raise UnsafeQuery(f"{node_type.__name__.upper()} is not allowed")

    cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE)}
    for table in stmt.find_all(exp.Table):
        name = table.name.lower()
        if name in cte_names:
            continue
        if table.db or name not in ALLOWED_TABLES:
            raise UnsafeQuery(f"table '{table.sql()}' is not queryable; "
                              f"allowed: {', '.join(sorted(ALLOWED_TABLES))}")

    for func in stmt.find_all(exp.Func):
        name = (func.name if isinstance(func, exp.Anonymous)
                else func.sql_name()).lower()
        if name in BLOCKED_FUNCTIONS:
            raise UnsafeQuery(f"function '{name}' is not allowed")

    return stmt.sql(dialect="postgres")


def run_readonly(engine, query: str):
    """Execute a validated SELECT in a read-only, time-limited transaction."""
    from sqlalchemy import text
    safe = validate_select(query)
    with engine.connect() as conn:
        with conn.begin():
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
            # escape colons so literals like '10:30' aren't read as bind params
            result = conn.execute(text(safe.replace(":", r"\:")))
            columns = list(result.keys())
            rows = [list(r) for r in result.fetchmany(MAX_ROWS + 1)]
    truncated = len(rows) > MAX_ROWS
    return columns, rows[:MAX_ROWS], truncated
