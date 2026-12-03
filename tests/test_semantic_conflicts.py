"""Semantic conflicts: one branch changes a function's contract, the other adds or changes a call."""
import os
import shutil
import subprocess
import textwrap

import pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")

AMOUNTS = textwrap.dedent('''\
    def parse_amount(text):
        value = text.strip()
        return int(value)


    def format_amount(cents):
        return str(cents)
''')

REPORT = textwrap.dedent('''\
    from amounts import parse_amount, format_amount


    def total(items):
        # add them up
        return sum(parse_amount(i) for i in items)


    def show(cents):
        return format_amount(cents)
''')

OTHER = textwrap.dedent('''\
    def parse_amount(text):
        return float(text)
''')

UTIL = "def helper(x):\n    return x * 2\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def on_branch(repo, branch, files, message):
    git(repo, "checkout", "-q", "-b", branch, "main")
    for rel, content in files.items():
        with open(os.path.join(repo, rel), "w") as f:
            f.write(content)
        git(repo, "add", rel)
    git(repo, "commit", "-q", "-m", message)
    git(repo, "checkout", "-q", "main")


@pytest.fixture
def repo(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "dev@example.com")
    git(root, "config", "user.name", "Dev")
    for rel, content in (("amounts.py", AMOUNTS), ("report.py", REPORT),
                         ("other.py", OTHER), ("util.py", UTIL)):
        with open(os.path.join(root, rel), "w") as f:
            f.write(content)
        git(root, "add", rel)
    git(root, "commit", "-q", "-m", "base")

    # a: parse_amount gains a required parameter
    on_branch(root, "a", {"amounts.py": AMOUNTS.replace(
        "def parse_amount(text):", "def parse_amount(text, currency):")}, "a: currency")
    # b: a new call to parse_amount in another file
    on_branch(root, "b", {"report.py": REPORT + textwrap.dedent('''

        def first(items):
            return parse_amount(items[0])
    ''')}, "b: first")
    # c: unrelated
    on_branch(root, "c", {"util.py": UTIL.replace("x * 2", "x * 3")}, "c: triple")
    return root


def semantic(report):
    return [(c["file"], c["function"], c["caller_file"], c["caller"], c["branches"], c["change"])
            for c in report["conflicts"] if c["kind"] == "semantic"]


def test_signature_change_vs_new_call_is_semantic(repo):
    import conflicts
    report = conflicts.find_conflicts(repo, "a", "b")
    assert semantic(report) == [
        ("amounts.py", "parse_amount", "report.py", "first", ["a", "b"], "signature")]
    assert not [c for c in report["conflicts"] if c["kind"] == "direct"]
    [c] = report["conflicts"]
    assert "parse_amount" in c["detail"] and "first" in c["detail"]
    assert "a" in c["detail"] and "b" in c["detail"]


def test_reported_whichever_branch_comes_first(repo):
    import conflicts
    assert semantic(conflicts.find_conflicts(repo, "b", "a")) == [
        ("amounts.py", "parse_amount", "report.py", "first", ["a", "b"], "signature")]


@pytest.mark.parametrize("pair", [("a", "c"), ("b", "c")])
def test_unrelated_branch_is_still_not_reported(repo, pair):
    import conflicts
    assert conflicts.find_conflicts(repo, *pair)["conflicts"] == []


def test_return_change_vs_changed_call_is_semantic(repo):
    import conflicts
    on_branch(repo, "d", {"amounts.py": AMOUNTS.replace(
        "return str(cents)", "return f'{cents / 100:.2f}'")}, "d: decimals")
    on_branch(repo, "e", {"report.py": REPORT.replace(
        "return format_amount(cents)", "return format_amount(cents) + ' EUR'")}, "e: currency")
    assert semantic(conflicts.find_conflicts(repo, "d", "e")) == [
        ("amounts.py", "format_amount", "report.py", "show", ["d", "e"], "returns")]


def test_body_only_change_is_not_a_contract_change(repo):
    import conflicts
    on_branch(repo, "f", {"amounts.py": AMOUNTS.replace(
        "    value = text.strip()\n", "    value = text.strip().replace(',', '')\n")}, "f: commas")
    assert conflicts.find_conflicts(repo, "f", "b")["conflicts"] == []


def test_caller_edit_that_does_not_touch_the_call_is_not_reported(repo):
    import conflicts
    on_branch(repo, "g", {"report.py": REPORT.replace("# add them up", "# sum of amounts")},
              "g: comment")
    assert conflicts.find_conflicts(repo, "a", "g")["conflicts"] == []


def test_calls_are_matched_through_imports_not_by_name(repo):
    import conflicts
    # h calls other.parse_amount (a different function with the same name)...
    on_branch(repo, "h", {"util.py": UTIL + textwrap.dedent('''

        from other import parse_amount


        def to_float(text):
            return parse_amount(text)
    ''')}, "h: other")
    assert conflicts.find_conflicts(repo, "a", "h")["conflicts"] == []
    # ...while an aliased import of amounts.parse_amount is still found
    on_branch(repo, "i", {"util.py": UTIL + textwrap.dedent('''

        from amounts import parse_amount as pa


        def cents(text):
            return pa(text)
    ''')}, "i: alias")
    assert semantic(conflicts.find_conflicts(repo, "a", "i")) == [
        ("amounts.py", "parse_amount", "util.py", "cents", ["a", "i"], "signature")]


def test_removed_function_vs_new_call(repo):
    import conflicts
    on_branch(repo, "j", {"amounts.py": AMOUNTS.split("\n\n\ndef format_amount")[0] + "\n"},
              "j: drop format_amount")
    on_branch(repo, "k", {"util.py": UTIL + textwrap.dedent('''

        from amounts import format_amount


        def label(c):
            return format_amount(c)
    ''')}, "k: label")
    assert semantic(conflicts.find_conflicts(repo, "j", "k")) == [
        ("amounts.py", "format_amount", "util.py", "label", ["j", "k"], "removed")]


def test_block6_direct_fixture_is_still_direct(repo):
    import conflicts
    on_branch(repo, "x", {"amounts.py": AMOUNTS.replace("int(value)", "int(value or 0)")}, "x")
    on_branch(repo, "y", {"amounts.py": AMOUNTS.replace("text.strip()", "text.strip(' $')")}, "y")
    report = conflicts.find_conflicts(repo, "x", "y")
    assert [(c["kind"], c["function"]) for c in report["conflicts"]] == [
        ("direct", "parse_amount")]


def test_cli_prints_semantic_conflicts(repo, capsys, monkeypatch):
    import sys

    import cli
    monkeypatch.setattr(sys, "argv", ["cli.py", "conflicts", "a", "b", "--path", repo])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "SEMANTIC" in out and "amounts.py:parse_amount" in out and "report.py:first" in out
