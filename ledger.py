from sqlalchemy import create_engine, text
import os
DATABASE_URL = os.getenv(
    "POSTGRES_URL",
    "postgresql+psycopg2://agent:agent123@localhost:5433/agentdb"
)

engine = create_engine(DATABASE_URL)

# The SQL console connects as a SELECT-only role when its password is set
# (guardrail G2); otherwise it falls back to the main engine, still inside a
# READ ONLY transaction.
READER_ROLE     = "ledger_reader"
READER_PASSWORD = os.getenv("LEDGER_READER_PASSWORD")
reader_engine = (
    create_engine(engine.url.set(username=READER_ROLE, password=READER_PASSWORD))
    if READER_PASSWORD else engine
)

def init_ledger():
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS audit_ledger (
                id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                timestamp           TIMESTAMPTZ NOT NULL DEFAULT now(),

                -- Trigger context
                trigger_type        VARCHAR(20) NOT NULL,
                trigger_file        TEXT NOT NULL,
                user_prompt         TEXT,

                -- Analyst output
                issue_type          VARCHAR(20) NOT NULL,
                issue_description   TEXT NOT NULL,
                affected_file       TEXT NOT NULL,
                line_start          INTEGER,
                line_end            INTEGER,

                -- Architect output
                diff                TEXT NOT NULL,
                entities_changed    JSONB NOT NULL,
                complexity_before   VARCHAR(20),
                complexity_after    VARCHAR(20),
                improvement         TEXT,

                -- Validator output
                validation_passed   BOOLEAN NOT NULL,
                sandbox_output      TEXT,
                tests_run           INTEGER DEFAULT 0,
                tests_passed        INTEGER DEFAULT 0,
                retry_count         INTEGER DEFAULT 0,

                -- Metadata
                agent_version       VARCHAR(10) DEFAULT 'v1.0'
            );
        """))
        conn.commit()
    migrate()
    import fixes
    import timings
    fixes.init_store()
    timings.init_store()
    _ensure_reader_role()
    print("audit_ledger table ready.")


# columns added after v1.0 — ADD COLUMN IF NOT EXISTS keeps old databases working
MIGRATIONS = [
    "ALTER TABLE audit_ledger ADD COLUMN IF NOT EXISTS triggered_by TEXT",
    "ALTER TABLE audit_ledger ADD COLUMN IF NOT EXISTS approved_by TEXT",
    "ALTER TABLE audit_ledger ADD COLUMN IF NOT EXISTS error_message TEXT",
]


def migrate():
    with engine.connect() as conn:
        for statement in MIGRATIONS:
            conn.execute(text(statement))
        conn.commit()


def _ensure_reader_role():
    if not READER_PASSWORD:
        return
    from psycopg2 import sql
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (READER_ROLE,))
        verb = "ALTER" if cur.fetchone() else "CREATE"
        cur.execute(sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(READER_ROLE), sql.Literal(READER_PASSWORD)))
        cur.execute(sql.SQL("GRANT SELECT ON audit_ledger, proposed_fixes, stage_timings TO {}").format(
            sql.Identifier(READER_ROLE)))
        raw.commit()
    finally:
        raw.close()


def write_log(entry: dict):
    with engine.connect() as conn:
        conn.execute(text("""
            INSERT INTO audit_ledger (
                trigger_type, trigger_file, user_prompt,
                issue_type, issue_description, affected_file,
                line_start, line_end,
                diff, entities_changed,
                complexity_before, complexity_after, improvement,
                validation_passed, sandbox_output,
                tests_run, tests_passed, retry_count,
                triggered_by, approved_by, error_message
            ) VALUES (
                :trigger_type, :trigger_file, :user_prompt,
                :issue_type, :issue_description, :affected_file,
                :line_start, :line_end,
                :diff, :entities_changed,
                :complexity_before, :complexity_after, :improvement,
                :validation_passed, :sandbox_output,
                :tests_run, :tests_passed, :retry_count,
                :triggered_by, :approved_by, :error_message
            )
        """), {"triggered_by": "unknown", "approved_by": None, "error_message": None,
               **entry})
        conn.commit()
        print(f"  Log entry written for {entry['affected_file']}")

def query_log(limit=10):
    with engine.connect() as conn:
        result = conn.execute(text("""
            SELECT id, timestamp, trigger_type, affected_file,
                   issue_type, complexity_before, complexity_after,
                   validation_passed, retry_count,
                   tests_run, tests_passed, entities_changed,
                   triggered_by, approved_by
            FROM audit_ledger
            ORDER BY timestamp DESC
            LIMIT :limit
        """), {"limit": limit})
        rows = result.fetchall()
        return rows

def query_by_entity(entity_name: str):
    with engine.connect() as conn:
        result = conn.execute(text("""
            SELECT id, timestamp, affected_file, issue_description,
                   issue_type, complexity_before, complexity_after,
                   validation_passed, retry_count,
                   tests_run, tests_passed, entities_changed,
                   triggered_by, approved_by
            FROM audit_ledger
            WHERE entities_changed @> :entity
            ORDER BY timestamp DESC
        """), {"entity": f'["{entity_name}"]'})
        rows = result.fetchall()
        return rows