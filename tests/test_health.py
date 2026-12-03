import os

os.environ.setdefault("OPENAI_API_KEY", "test-key")

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402


def test_health_needs_no_database(monkeypatch):
    import db

    def no_db():
        raise AssertionError("/health must not touch Neo4j")

    monkeypatch.setattr(db, "get_driver", no_db)
    r = TestClient(api.app).get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
