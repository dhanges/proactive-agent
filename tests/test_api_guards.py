import pytest
from fastapi.testclient import TestClient

import api
import limits


class _FakeSession:
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def run(self, *a, **k):
        class R:
            def single(self_inner): return {"count": 3}
        return R()


class _FakeDriver:
    def session(self): return _FakeSession()


@pytest.fixture
def client(monkeypatch):
    import db
    monkeypatch.setattr(db, "get_driver", lambda: _FakeDriver())
    monkeypatch.setattr(api, "find_relevant_file", lambda path, prompt: [])
    monkeypatch.setattr(limits, "_prompt_minute", limits.SlidingWindowLimiter(5, 60))
    monkeypatch.setattr(limits, "_prompt_day", limits.SlidingWindowLimiter(50, 86400))
    return TestClient(api.app)


def test_sixth_prompt_in_a_minute_gets_429(client):
    body = {"path": "/app/repo", "prompt": "optimise find_duplicates"}
    for _ in range(5):
        assert client.post("/api/prompt", json=body).status_code == 200
    r = client.post("/api/prompt", json=body)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0


def test_oversized_prompt_rejected(client):
    r = client.post("/api/prompt", json={"path": "/app/repo", "prompt": "x" * 5000})
    assert r.status_code == 400


def test_unscanned_repo_is_not_crawled(client, monkeypatch):
    class Empty(_FakeSession):
        def run(self, *a, **k):
            class R:
                def single(self_inner): return {"count": 0}
            return R()
    import db
    monkeypatch.setattr(db, "get_driver", lambda: type("D", (), {"session": lambda self: Empty()})())
    import crawler
    monkeypatch.setattr(crawler, "crawl", lambda *a, **k: pytest.fail("prompt must not crawl"))
    r = client.post("/api/prompt", json={"path": "/new/repo", "prompt": "fix foo"})
    assert r.status_code == 409


@pytest.mark.parametrize("query", ["SELECT 1; DROP TABLE audit_ledger",
                                   "SELECT pg_read_file('/etc/passwd')"])
def test_sql_console_rejects_before_touching_db(client, query):
    r = client.post("/api/sql", json={"query": query})
    assert r.json()["status"] == "error"
