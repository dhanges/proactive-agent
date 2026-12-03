"""
Smoke tests for the external services. Marked `integration`: excluded from
`make check`, run with `make test-integration` while `docker compose up`
(or equivalent) provides Neo4j, Postgres and a Docker daemon.
"""
import pytest

pytestmark = pytest.mark.integration


def test_neo4j_answers():
    from db import get_driver
    with get_driver().session() as session:
        assert session.run("RETURN 1 AS x").single()["x"] == 1


def test_postgres_answers():
    from sqlalchemy import text

    from ledger import engine
    with engine.connect() as conn:
        assert conn.execute(text("SELECT 1")).scalar() == 1


def test_docker_daemon_answers():
    import docker
    assert docker.from_env().ping()
