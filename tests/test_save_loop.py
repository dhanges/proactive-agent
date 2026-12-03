"""Save-loop protection: the agent's own writes must not retrigger the pipeline."""
import os
import watcher
import commit_tool
from hashing import file_hash


def test_own_write_is_recognised_once(tmp_path):
    path = str(tmp_path / "a.py")
    new = "def f():\n    return 1\n"
    watcher.mark_committed(path, new)
    with open(path, "w") as f:
        f.write(new)
    real = os.path.realpath(path)
    assert watcher._is_own_write(real, file_hash(real))
    # consumed: an identical later event is no longer treated as the agent's
    assert not watcher._is_own_write(real, file_hash(real))


def test_user_edit_after_agent_write_is_not_suppressed(tmp_path):
    path = str(tmp_path / "a.py")
    watcher.mark_committed(path, "def f():\n    return 1\n")
    with open(path, "w") as f:
        f.write("def f():\n    return 2\n")  # user changed it before the event fired
    real = os.path.realpath(path)
    assert not watcher._is_own_write(real, file_hash(real))


def test_apply_fix_registers_hash_and_writes_atomically(tmp_path):
    path = tmp_path / "a.py"
    path.write_text("def f():\n    return 0\n")
    os.chmod(path, 0o640)
    new = "def f():\n    return 1\n"
    commit_tool.apply_fix_to_disk(str(path), new)
    assert path.read_text() == new
    assert oct(os.stat(path).st_mode & 0o777) == "0o640"
    assert [p.name for p in tmp_path.iterdir()] == ["a.py"]  # no temp left behind
    real = os.path.realpath(str(path))
    assert watcher._is_own_write(real, file_hash(real))


class _FakeUpdate:
    def __init__(self, changed):
        self.changed = changed


def _process_with(monkeypatch, tmp_path, changed, own_write):
    path = tmp_path / "a.py"
    path.write_text("def f():\n    return 1\n")
    if own_write:
        watcher.mark_committed(str(path), path.read_text())
    calls = []
    monkeypatch.setattr(watcher, "update_file",
                        lambda parsed: {"skipped": False, "changed": changed, "removed": []})
    import complexity_analyzer, orchestrator
    monkeypatch.setattr(complexity_analyzer, "update_complexity_in_graph",
                        lambda fp, only=None: calls.append(("complexity", only)))
    monkeypatch.setattr(orchestrator, "run_pipeline",
                        lambda fp, changed_entities=None, triggered_by=None:
                        calls.append(("pipeline", changed_entities)))
    handler = watcher.CodeChangeHandler(str(tmp_path))
    handler._process(os.path.realpath(str(path)))
    return calls


def test_process_runs_pipeline_on_semantic_change(monkeypatch, tmp_path):
    calls = _process_with(monkeypatch, tmp_path, ["f"], own_write=False)
    assert calls == [("complexity", ["f"]), ("pipeline", ["f"])]


def test_process_skips_pipeline_for_formatting_only(monkeypatch, tmp_path):
    calls = _process_with(monkeypatch, tmp_path, [], own_write=False)
    assert ("pipeline", []) not in calls and all(c[0] != "pipeline" for c in calls)


def test_process_updates_graph_but_not_pipeline_for_own_write(monkeypatch, tmp_path):
    calls = _process_with(monkeypatch, tmp_path, ["f"], own_write=True)
    assert calls == [("complexity", ["f"])]


def test_debounce_ignores_non_source_files(tmp_path):
    handler = watcher.CodeChangeHandler(str(tmp_path))
    for name in ["test_a.py", "a.py.swp", "generated_tests/test_x.py", "notes.md"]:
        handler._debounce(str(tmp_path / name))
    assert not watcher._timers


def test_apply_fix_keeps_file_owner(tmp_path, monkeypatch):
    path = tmp_path / "a.py"
    path.write_text("x = 0\n")
    chowned = []
    import fsutil
    monkeypatch.setattr(fsutil.os, "geteuid", lambda: 0)
    monkeypatch.setattr(fsutil.os, "chown", lambda p, u, g: chowned.append((u, g)))
    commit_tool.apply_fix_to_disk(str(path), "x = 1\n")
    st = os.stat(path)
    assert chowned == [(st.st_uid, st.st_gid)]
