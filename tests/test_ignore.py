import os
from ignore import is_ignored, is_source_file, find_source_files, reload_repo_spec


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").close()


def test_ignored_dirs_and_editor_files(tmp_path):
    root = str(tmp_path)
    for rel in ["generated_tests/test_a.py", ".git/x.py", "venv/lib/x.py",
                "node_modules/y.py", "__pycache__/a.py", ".proactive/snap.py"]:
        assert is_ignored(os.path.join(root, rel), root), rel
    for name in ["a.py.swp", "a.py~", ".#a.py", "4913", "a.pyc"]:
        assert is_ignored(os.path.join(root, name), root), name
    assert not is_ignored(os.path.join(root, "pkg", "a.py"), root)


def test_ancestor_dirs_outside_repo_are_not_checked(tmp_path):
    root = tmp_path / "build" / "env" / "myrepo"
    assert not is_ignored(str(root / "app.py"), str(root))


def test_path_outside_repo_is_ignored(tmp_path):
    assert is_ignored(str(tmp_path / "other.py"), str(tmp_path / "repo"))


def test_gitignore_and_proactiveignore(tmp_path):
    root = str(tmp_path)
    (tmp_path / ".gitignore").write_text("secret/\n*.gen.py\n")
    (tmp_path / ".proactiveignore").write_text("vendor/\n")
    reload_repo_spec()
    assert is_ignored(os.path.join(root, "secret", "a.py"), root)
    assert is_ignored(os.path.join(root, "x.gen.py"), root)
    assert is_ignored(os.path.join(root, "vendor", "lib.py"), root)
    assert not is_ignored(os.path.join(root, "src", "lib.py"), root)


def test_source_files_exclude_tests(tmp_path):
    root = str(tmp_path)
    for rel in ["a.py", "pkg/b.py", "test_a.py", "pkg/b_test.py",
                "generated_tests/test_x.py", "notes.txt"]:
        _touch(os.path.join(root, rel))
    reload_repo_spec()
    found = sorted(os.path.relpath(p, root) for p in find_source_files(root))
    assert found == ["a.py", os.path.join("pkg", "b.py")]
    assert not is_source_file(os.path.join(root, "test_a.py"), root)
