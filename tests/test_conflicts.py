"""Branch conflict check (conflicts.py): direct conflicts, read-only on the working tree."""
import os
import shutil
import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")

CALC = textwrap.dedent('''\
    def parse_amount(text):
        """Parse '12.50' into cents."""
        whole, _, frac = text.partition(".")
        return int(whole) * 100 + int(frac or 0)


    def format_amount(cents):
        return f"{cents // 100}.{cents % 100:02d}"


    class Ledger:
        def add(self, text):
            self.total = getattr(self, "total", 0) + parse_amount(text)
            return self.total
''')

UTIL = textwrap.dedent('''\
    def helper(x):
        return x * 2
''')


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit_file(repo, rel, content, message):
    path = os.path.join(str(repo), rel)
    with open(path, "w") as f:
        f.write(content)
    git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "dev@example.com")
    git(root, "config", "user.name", "Dev")
    commit_file(root, "calc.py", CALC, "calc")
    commit_file(root, "util.py", UTIL, "util")

    git(root, "checkout", "-q", "-b", "a")
    commit_file(root, "calc.py", CALC.replace("int(frac or 0)", "int((frac or '0')[:2])"),
                "a: clamp fraction")
    git(root, "checkout", "-q", "main")

    git(root, "checkout", "-q", "-b", "b")
    commit_file(root, "calc.py", CALC.replace('    """Parse \'12.50\' into cents."""\n',
                                              '    """Parse \'12.50\' into cents."""\n'
                                              '    text = text.strip()\n'), "b: strip")
    git(root, "checkout", "-q", "main")

    git(root, "checkout", "-q", "-b", "c")
    commit_file(root, "util.py", UTIL.replace("x * 2", "x * 3"), "c: triple")
    git(root, "checkout", "-q", "main")
    return str(root)


def direct(report):
    return {(c["file"], c["function"]) for c in report["conflicts"] if c["kind"] == "direct"}


def test_branches_editing_the_same_function_conflict(repo):
    import conflicts
    report = conflicts.find_conflicts(repo, "a", "b", base="main")
    assert direct(report) == {("calc.py", "parse_amount")}
    [c] = report["conflicts"]
    assert c["branches"] == ["a", "b"]


@pytest.mark.parametrize("pair", [("a", "c"), ("b", "c"), ("c", "a")])
def test_unrelated_branch_is_not_reported(repo, pair):
    import conflicts
    assert conflicts.find_conflicts(repo, *pair, base="main")["conflicts"] == []


def test_working_tree_and_branch_are_untouched(repo):
    import conflicts
    git(repo, "checkout", "-q", "c")
    with open(os.path.join(repo, "util.py"), "a") as f:
        f.write("# uncommitted edit\n")
    before = (git(repo, "rev-parse", "--abbrev-ref", "HEAD"), git(repo, "rev-parse", "HEAD"),
              git(repo, "status", "--porcelain"), open(os.path.join(repo, "util.py")).read())

    conflicts.find_conflicts(repo, "a", "b", base="main")

    after = (git(repo, "rev-parse", "--abbrev-ref", "HEAD"), git(repo, "rev-parse", "HEAD"),
             git(repo, "status", "--porcelain"), open(os.path.join(repo, "util.py")).read())
    assert after == before
    assert git(repo, "stash", "list") == ""


def test_new_function_added_on_both_branches_conflicts(repo):
    import conflicts
    for branch, body in (("a", "return 1"), ("c", "return 2")):
        git(repo, "checkout", "-q", branch)
        commit_file(repo, "util.py", UTIL + f"\n\ndef shared():\n    {body}\n", f"{branch}: shared")
    git(repo, "checkout", "-q", "main")
    assert ("util.py", "shared") in direct(conflicts.find_conflicts(repo, "a", "c"))


def test_methods_and_lines_appended_to_a_function(repo):
    import conflicts
    for branch, extra in (("a", "print('a')"), ("c", "print('c')")):
        git(repo, "checkout", "-q", branch)
        content = open(os.path.join(repo, "calc.py")).read()
        commit_file(repo, "calc.py", content.replace(
            "        return self.total\n", f"        {extra}\n        return self.total\n"),
            f"{branch}: method")
    git(repo, "checkout", "-q", "main")
    assert ("calc.py", "Ledger.add") in direct(conflicts.find_conflicts(repo, "a", "c"))


def test_base_defaults_to_main_and_uses_the_merge_base(repo):
    import conflicts
    # main moves on after the branches forked: its own edits are not branch changes
    commit_file(repo, "util.py", UTIL.replace("x * 2", "x + x"), "main: refactor helper")
    assert conflicts.find_conflicts(repo, "a", "c")["conflicts"] == []
    assert direct(conflicts.find_conflicts(repo, "a", "b")) == {("calc.py", "parse_amount")}


def test_base_falls_back_to_the_remote_tracking_branch(repo):
    import conflicts
    git(repo, "update-ref", "refs/remotes/origin/main", "main")
    git(repo, "branch", "-m", "main", "trunk")
    assert direct(conflicts.find_conflicts(repo, "a", "b")) == {("calc.py", "parse_amount")}
    git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    with pytest.raises(conflicts.GitError, match="origin/main"):
        conflicts.find_conflicts(repo, "a", "b")


def test_unknown_branch_is_a_clear_error(repo):
    import conflicts
    with pytest.raises(conflicts.GitError, match="no-such-branch"):
        conflicts.find_conflicts(repo, "a", "no-such-branch")


def test_not_a_git_repository(tmp_path):
    import conflicts
    with pytest.raises(conflicts.GitError):
        conflicts.find_conflicts(str(tmp_path), "a", "b")


# ── hunk parsing ─────────────────────────────────────────────────────────

def test_parse_unified_zero_diff():
    import conflicts
    diff = textwrap.dedent("""\
        diff --git a/calc.py b/calc.py
        index 1..2 100644
        --- a/calc.py
        +++ b/calc.py
        @@ -4 +4 @@ def parse_amount(text):
        -    return 1
        +    return 2
        @@ -9,0 +10,2 @@
        +x
        +y
        diff --git a/old.py b/new.py
        similarity index 90%
        rename from old.py
        rename to new.py
        --- a/old.py
        +++ b/new.py
        @@ -2,3 +2 @@
        -a
        -b
        -c
        +d
        diff --git a/gone.py b/gone.py
        deleted file mode 100644
        --- a/gone.py
        +++ /dev/null
        @@ -1,2 +0,0 @@
        -x
        -y
    """)
    files = conflicts.parse_diff(diff)
    assert files["calc.py"] == {"old_path": "calc.py", "old": {4}, "new": {4, 10, 11}}
    assert files["new.py"] == {"old_path": "old.py", "old": {2, 3, 4}, "new": {2}}
    assert files["gone.py"] == {"old_path": "gone.py", "old": {1, 2}, "new": set()}


# ── CLI and API ──────────────────────────────────────────────────────────

def test_cli_reports_and_exits_1_on_conflicts(repo, monkeypatch, capsys):
    import cli
    monkeypatch.setattr(sys, "argv", ["cli.py", "conflicts", "a", "b", "--path", repo])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "DIRECT" in out and "calc.py:parse_amount" in out

    monkeypatch.setattr(sys, "argv", ["cli.py", "conflicts", "a", "c", "--path", repo])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert "No conflicts" in capsys.readouterr().out


def test_api_conflicts(repo):
    from fastapi.testclient import TestClient

    import api
    client = TestClient(api.app)
    body = client.get("/api/conflicts", params={"a": "a", "b": "b", "path": repo}).json()
    assert body["status"] == "ok"
    assert [(c["kind"], c["file"], c["function"]) for c in body["conflicts"]] == [
        ("direct", "calc.py", "parse_amount")]
    bad = client.get("/api/conflicts", params={"a": "a", "b": "nope", "path": repo}).json()
    assert bad["status"] == "error" and "nope" in bad["message"]
