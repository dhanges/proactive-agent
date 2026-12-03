"""`cli.py scan --graph-only` syncs the graph and nothing else: no LLM calls."""
import sys

import cli
import complexity_analyzer
import crawler
import llm
import orchestrator


def test_graph_only_scan_makes_no_llm_test_or_pipeline_calls(tmp_path, monkeypatch):
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n")
    written = []

    def forbidden(name):
        def _fail(*a, **k):
            raise AssertionError(f"{name} must not run in --graph-only")
        return _fail

    monkeypatch.setattr(crawler, "remove_missing_files", lambda d, files: set())
    monkeypatch.setattr(crawler, "update_file", lambda parsed, **kw: (
        written.append(parsed["filepath"]) or {"skipped": False, "changed": ["f"], "removed": []}))
    monkeypatch.setattr(crawler, "relink", lambda root, files: {
        "callers": 0, "calls": 0, "imports": 0})
    monkeypatch.setattr(crawler, "generate_tests_for_repo", forbidden("test generation"))
    monkeypatch.setattr(complexity_analyzer, "update_complexity_in_graph", forbidden("complexity"))
    monkeypatch.setattr(orchestrator, "run_pipeline", forbidden("the fix pipeline"))
    monkeypatch.setattr(llm, "complete", forbidden("an LLM call"))
    monkeypatch.setattr(sys, "argv", ["cli.py", "scan", str(tmp_path), "--graph-only"])

    cli.main()

    assert written == [str(tmp_path / "mod.py")]
