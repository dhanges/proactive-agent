"""
Branch conflict check between two branches.

  direct    both branches change the same function
  semantic  one branch changes a function's parameters or return statements
            (or removes it), the other adds or changes a call that resolves
            to it (resolver.py, on that branch's own tree, one hop)

For each branch, `git diff <merge-base>...<branch>` hunks are mapped to
functions: removed or modified lines through the function line ranges at
the merge-base, added lines through the ranges on the branch (which also
catches functions new on the branch). Ranges come from the same parser that
builds the graph, run on the file at that revision, since the live graph
reflects whatever is checked out, not the base.

Read-only: only `git diff`, `git merge-base`, `git rev-parse` and
`git cat-file` are used; nothing is checked out and the working tree, index
and current branch are never touched.
"""
import ast
import os
import re
import subprocess
from dataclasses import dataclass, field

from parser import call_sites, parse_source
from resolver import Index

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class GitError(RuntimeError):
    pass


def _git(repo, *args, input=None) -> str:
    """Run a read-only git command. safe.directory: the API container runs as
    root over a bind-mounted repo owned by another user."""
    repo = os.path.abspath(repo)
    try:
        out = subprocess.run(
            ["git", "-c", f"safe.directory={repo}", "-C", repo, *args],
            input=input, capture_output=True, check=False,
            text=not isinstance(input, bytes), timeout=60)
    except FileNotFoundError as e:
        raise GitError("git is not installed") from e
    if out.returncode != 0:
        err = out.stderr if isinstance(out.stderr, str) else out.stderr.decode("utf-8", "replace")
        raise GitError(f"git {' '.join(args[:2])}: {err.strip()}")
    return out.stdout


def _resolve(repo, rev) -> str:
    try:
        return _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").strip()
    except GitError:
        raise GitError(f"unknown branch or revision: {rev}") from None


def parse_diff(text: str) -> dict:
    """
    `git diff --unified=0` output -> {new_path: {"old_path", "old": lines, "new": lines}}.
    old: line numbers removed or changed on the old side; new: lines added on
    the new side. A deleted file is keyed by its old path.
    """
    files, current = {}, None
    old_path = new_path = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current, old_path, new_path = None, None, None
        elif line.startswith("--- "):
            old_path = None if line[4:] == "/dev/null" else line[4:].removeprefix("a/")
        elif line.startswith("+++ "):
            new_path = None if line[4:] == "/dev/null" else line[4:].removeprefix("b/")
            key = new_path or old_path
            current = files.setdefault(key, {"old_path": old_path or new_path,
                                             "old": set(), "new": set()})
        elif current is not None:
            m = _HUNK.match(line)
            if m:
                o_start, o_count = int(m[1]), int(m[2]) if m[2] is not None else 1
                n_start, n_count = int(m[3]), int(m[4]) if m[4] is not None else 1
                current["old"].update(range(o_start, o_start + o_count))
                current["new"].update(range(n_start, n_start + n_count))
    return files


def read_files(repo, rev, paths) -> dict:
    """{path: bytes} for files at a revision, in one `git cat-file --batch` call."""
    paths = [p for p in paths if p]
    if not paths:
        return {}
    raw = _git(repo, "cat-file", "--batch",
               input="".join(f"{rev}:{p}\n" for p in paths).encode())
    out, pos = {}, 0
    for p in paths:
        end = raw.index(b"\n", pos)
        header = raw[pos:end].decode()
        pos = end + 1
        if header.endswith(" missing"):
            continue
        size = int(header.split()[2])
        out[p] = raw[pos:pos + size]
        pos += size + 1
    return out


def function_ranges(source: bytes, path: str) -> dict:
    """{(class or None, name): (start_line, end_line)} for one file's source."""
    parsed = parse_source(source, path)
    ranges = {(None, f["name"]): (f["start_line"], f["end_line"]) for f in parsed["functions"]}
    for c in parsed["classes"]:
        for m in c["methods"]:
            ranges[(c["name"], m["name"])] = (m["start_line"], m["end_line"])
    return ranges


def _touched(ranges, lines):
    return {key for key, (start, end) in ranges.items()
            if any(start <= n <= end for n in lines)}


def display(cls, name):
    return f"{cls}.{name}" if cls else name


@dataclass
class BranchChanges:
    branch: str
    merge_base: str
    head: str
    files: dict                                   # parse_diff output
    old_sources: dict = field(default_factory=dict)
    new_sources: dict = field(default_factory=dict)
    changed: set = field(default_factory=set)     # {(path, class, name)}


def _resolve_base(repo, base) -> str:
    """The base branch, or origin/<base> when there's no local branch of that name."""
    try:
        return _resolve(repo, base)
    except GitError:
        try:
            return _resolve(repo, f"origin/{base}")
        except GitError:
            raise GitError(f"unknown base branch: {base} (also tried origin/{base})") from None


def branch_changes(repo, base, branch) -> BranchChanges:
    base_sha, head = _resolve_base(repo, base), _resolve(repo, branch)
    merge_base = _git(repo, "merge-base", base_sha, head).strip()
    diff = _git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff", "-M",
                merge_base, head, "--", "*.py")
    files = parse_diff(diff)
    changes = BranchChanges(branch=branch, merge_base=merge_base, head=head, files=files)
    changes.old_sources = read_files(repo, merge_base, {f["old_path"] for f in files.values()})
    changes.new_sources = read_files(repo, head, set(files))
    for path, f in files.items():
        if f["old_path"] in changes.old_sources:
            old = function_ranges(changes.old_sources[f["old_path"]], f["old_path"])
            changes.changed |= {(path, cls, name) for cls, name in _touched(old, f["old"])}
        if path in changes.new_sources:
            new = function_ranges(changes.new_sources[path], path)
            changes.changed |= {(path, cls, name) for cls, name in _touched(new, f["new"])}
    return changes


# ── semantic conflicts ───────────────────────────────────────────────────

def _returns(node):
    """Return expressions of a function, in order, skipping nested definitions."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(child, ast.Return):
            yield ast.dump(child.value) if child.value is not None else "None"
        yield from _returns(child)


def contracts(source: bytes) -> dict:
    """{(class or None, name): (signature, returns)} compared formatting-insensitively."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}
    out = {}

    def add(cls, fn):
        out[(cls, fn.name)] = (ast.dump(fn.args), tuple(_returns(fn)))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(None, node)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add(node.name, item)
    return out


def contract_changes(changes: BranchChanges) -> dict:
    """{(path, class, name): "signature" | "returns" | "removed"} for functions
    the branch changed whose parameters or return statements differ."""
    found = {}
    for path, f in changes.files.items():
        old = changes.old_sources.get(f["old_path"])
        if old is None:
            continue
        new = changes.new_sources.get(path)
        before, after = contracts(old), contracts(new) if new is not None else {}
        for key, (signature, returns) in before.items():
            if (path, *key) not in changes.changed:
                continue
            if key not in after:
                found[(path, *key)] = "removed"
            elif after[key][0] != signature:
                found[(path, *key)] = "signature"
            elif after[key][1] != returns:
                found[(path, *key)] = "returns"
    return found


def branch_index(repo, rev) -> Index:
    """Call-resolution index over every Python file at a revision."""
    root = os.path.abspath(repo)
    names = [n for n in _git(repo, "ls-tree", "-r", "--name-only", rev).splitlines()
             if n.endswith(".py")]
    sources = read_files(repo, rev, names)
    return Index.from_parsed([parse_source(src, os.path.join(root, rel))
                              for rel, src in sources.items()])


def changed_calls(repo, changes: BranchChanges, targets) -> list:
    """
    [(caller path, class, name, target key)] for calls the branch added or
    changed (the call's lines are among its added lines) that resolve, on
    that branch, to one of `targets`.
    """
    root = os.path.abspath(repo)
    index, found = None, []
    for path, f in changes.files.items():
        source = changes.new_sources.get(path)
        if source is None or not f["new"]:
            continue
        for (cls, name), refs in call_sites(source).items():
            if (path, cls, name) not in changes.changed:
                continue
            for ref in refs:
                if not any(ref["start"] <= n <= ref["end"] for n in f["new"]):
                    continue
                if index is None:
                    index = branch_index(repo, changes.head)
                for _, tfile, tcls, tname in index.resolve_call(
                        os.path.join(root, path), cls, ref):
                    key = (os.path.relpath(tfile, root), tcls, tname)
                    if key in targets:
                        found.append((path, cls, name, key))
    return found


_VERBS = {"signature": "changes the signature of", "returns": "changes what {f} returns",
          "removed": "removes"}


def _semantic(contract_branch, call_branch, repo):
    changed = contract_changes(contract_branch)
    if not changed:
        return []
    out = []
    for cpath, ccls, cname, key in changed_calls(repo, call_branch, set(changed)):
        tpath, tcls, tname = key
        fn, caller = display(tcls, tname), display(ccls, cname)
        verb = _VERBS[changed[key]]
        action = verb.format(f=fn) if "{f}" in verb else f"{verb} {fn}"
        out.append({
            "kind": "semantic", "file": tpath, "function": fn,
            "caller_file": cpath, "caller": caller, "change": changed[key],
            "branches": [contract_branch.branch, call_branch.branch],
            "detail": f"{contract_branch.branch} {action}; {call_branch.branch} "
                      f"adds or changes a call to it in {cpath}:{caller}"})
    return out


def find_conflicts(repo, a, b, base="main") -> dict:
    """
    Direct: functions changed on both branches since each forked from base.
    Semantic: one branch changes a function's parameters or return statements
    (or removes it) and the other adds or changes a call that resolves to it.
    """
    ca, cb = branch_changes(repo, base, a), branch_changes(repo, base, b)
    found = [{"kind": "direct", "file": path, "function": display(cls, name),
              "branches": [a, b],
              "detail": f"{display(cls, name)} is changed on both {a} and {b}"}
             for path, cls, name in sorted(ca.changed & cb.changed,
                                           key=lambda k: (k[0], k[1] or "", k[2]))]
    semantic = _semantic(ca, cb, repo) + _semantic(cb, ca, repo)
    unique = {(c["file"], c["function"], c["caller_file"], c["caller"],
               tuple(c["branches"])): c for c in semantic}
    found += [unique[k] for k in sorted(unique)]
    return {"a": a, "b": b, "base": base, "conflicts": found}


def format_report(report: dict) -> str:
    head = f"Conflicts between {report['a']} and {report['b']} (base {report['base']}):"
    if not report["conflicts"]:
        return f"{head}\n  No conflicts."
    lines = [head]
    for c in report["conflicts"]:
        where = f"{c['file']}:{c['function']}"
        if c["kind"] == "semantic":
            where += f" <- {c['caller_file']}:{c['caller']}"
        lines.append(f"  {c['kind'].upper():<9} {where:<40} {c['detail']}")
    return "\n".join(lines)
