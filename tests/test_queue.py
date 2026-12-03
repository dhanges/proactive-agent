import orchestrator


def setup_function():
    orchestrator._pipeline_queue.clear()
    orchestrator._last_analyzed.clear()


def test_repeat_saves_collapse_and_merge_changed(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    with orchestrator._queue_lock:
        assert orchestrator._enqueue(str(f), None, ["foo"])
        assert not orchestrator._enqueue(str(f), None, ["bar"])
        assert not orchestrator._enqueue(str(f), None, ["foo"])
    assert len(orchestrator._pipeline_queue) == 1
    item = next(iter(orchestrator._pipeline_queue.values()))
    assert item["changed"] == ["bar", "foo"]


def test_unknown_changes_widen_to_whole_file(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    with orchestrator._queue_lock:
        orchestrator._enqueue(str(f), None, ["foo"])
        orchestrator._enqueue(str(f), None, None)
    assert next(iter(orchestrator._pipeline_queue.values()))["changed"] is None


def test_prompts_dont_merge_with_saves_or_other_prompts(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    with orchestrator._queue_lock:
        orchestrator._enqueue(str(f), None, ["foo"])
        orchestrator._enqueue(str(f), "Speed up foo", None)
        orchestrator._enqueue(str(f), "speed  up FOO", None)  # same prompt, normalized
        orchestrator._enqueue(str(f), "fix bar", None)
    assert len(orchestrator._pipeline_queue) == 3


def test_dequeue_skips_already_analysed_and_deleted_files(tmp_path):
    from hashing import file_hash
    import os
    a, b, c = (tmp_path / n for n in ("a.py", "b.py", "c.py"))
    for p in (a, b, c):
        p.write_text(f"# {p.name}\n")
    with orchestrator._queue_lock:
        for p in (a, b, c):
            orchestrator._enqueue(str(p), None, ["f"])
        orchestrator._last_analyzed[os.path.realpath(str(a))] = file_hash(str(a))
        c.unlink()
        item = orchestrator._next_runnable()
        assert item["file"] == str(b)
        assert orchestrator._next_runnable() is None
