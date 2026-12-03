import os
import fnmatch
from functools import lru_cache

import pathspec

# directories the agent never parses, watches or copies
IGNORED_DIRS = {
    # agent-owned
    "generated_tests", ".proactive",
    # vcs and environments
    ".git", ".hg", "venv", ".venv", "env", "node_modules", "site-packages",
    # build and cache
    "__pycache__", "build", "dist", ".tox",
    ".pytest_cache", ".mypy_cache", ".ruff_cache",
}

# editor temp files and compiled artifacts
IGNORED_FILE_PATTERNS = ["*.pyc", "*.swp", "*.swx", "*~", ".#*", "4913"]

SOURCE_EXTENSIONS = (".py",)


@lru_cache(maxsize=32)
def _repo_spec(repo_root: str):
    """Combined .gitignore + .proactiveignore spec for a repo root."""
    lines = []
    for name in (".gitignore", ".proactiveignore"):
        path = os.path.join(repo_root, name)
        if os.path.exists(path):
            with open(path) as f:
                lines.extend(f.read().splitlines())
    if not lines:
        return None
    return pathspec.GitIgnoreSpec.from_lines(lines)


def reload_repo_spec():
    _repo_spec.cache_clear()


def is_ignored_dir(name: str) -> bool:
    return name in IGNORED_DIRS or name.startswith(".")


def is_ignored(path: str, repo_root: str = None) -> bool:
    """
    True if the agent should never parse, watch or copy this path.
    Only components below repo_root are checked, so a repo that itself
    lives under e.g. ~/build/ is not ignored wholesale.
    """
    path = os.path.realpath(path)
    if repo_root:
        root = os.path.realpath(repo_root)
        rel = os.path.relpath(path, root)
        if rel.startswith(".."):
            return True  # outside the repo
    else:
        root, rel = None, path.lstrip(os.sep)

    parts = rel.split(os.sep)
    if any(is_ignored_dir(p) for p in parts[:-1]):
        return True
    if any(fnmatch.fnmatch(parts[-1], pat) for pat in IGNORED_FILE_PATTERNS):
        return True
    if root:
        spec = _repo_spec(root)
        if spec and spec.match_file(rel):
            return True
    return False


def is_test_file(path: str) -> bool:
    name = os.path.basename(path)
    return name.startswith("test_") or name.endswith("_test.py")


def is_source_file(path: str, repo_root: str = None) -> bool:
    """A file the pipeline should parse into the graph and analyse."""
    return (path.endswith(SOURCE_EXTENSIONS)
            and not is_test_file(path)
            and not is_ignored(path, repo_root))


def find_source_files(directory: str) -> list:
    files = []
    for root, dirs, names in os.walk(directory):
        dirs[:] = [d for d in dirs if not is_ignored_dir(d)]
        for name in names:
            path = os.path.join(root, name)
            if is_source_file(path, directory):
                files.append(path)
    return files
