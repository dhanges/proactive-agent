"""
Who caused an action. Watch triggers use the repo's `git config user.email`;
API calls use the X-Actor header. Every lookup falls back to "unknown",
never an empty string.
"""
import os
import re
import subprocess

UNKNOWN = "unknown"
MAX_LEN = 200


def clean(value) -> str:
    value = (value or "").strip()[:MAX_LEN]
    return value or UNKNOWN


def from_header(headers) -> str:
    return clean(headers.get("X-Actor"))


def _email_from_git_config(path: str):
    """Read [user] email from the nearest .git/config without the git binary."""
    current = os.path.abspath(path)
    while True:
        config = os.path.join(current, ".git", "config")
        if os.path.isfile(config):
            section = None
            with open(config) as f:
                for line in f:
                    line = line.strip()
                    header = re.match(r"\[([^\]\s]+)", line)
                    if header:
                        section = header.group(1).lower()
                        continue
                    m = re.match(r"email\s*=\s*(.+)", line)
                    if section == "user" and m:
                        return m.group(1).strip().strip('"')
            return None
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def git_actor(path: str) -> str:
    """The repo's git user.email (repo, then global config), else "unknown"."""
    directory = path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))
    try:
        out = subprocess.run(["git", "-C", directory, "config", "user.email"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return clean(out.stdout)
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        pass  # no git binary (e.g. the slim API image): read the file directly
    return clean(_email_from_git_config(directory))
