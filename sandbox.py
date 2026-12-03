"""
The one sandbox runner. build_package copies a repository (minus ignored
paths and secrets) into a temp dir; run_pytest runs pytest on it inside a
throwaway container with no network, no capabilities, PID and memory
limits, a read-only mount and a wall-clock timeout.
"""
import hashlib
import io
import os
import shutil
import tempfile
import threading

from ignore import is_ignored, is_ignored_dir

TIMEOUT_SECONDS = int(os.getenv("SANDBOX_TIMEOUT_SECONDS", "60"))
# caps on the repo copy, so a huge repo fails fast instead of filling /tmp
MAX_FILES = int(os.getenv("SANDBOX_MAX_FILES", "5000"))
MAX_MB = int(os.getenv("SANDBOX_MAX_MB", "50"))
CODE_DIR = "/code"


class SandboxTooLarge(ValueError):
    """The repo copy would exceed SANDBOX_MAX_FILES or SANDBOX_MAX_MB."""

# The container has no network, so pytest is baked into a small image,
# built once on first use. Keep the pin in step with requirements.txt.
PYTEST_VERSION = "9.0.3"
DOCKERFILE = f"""FROM python:3.11-slim
RUN pip install --no-cache-dir pytest=={PYTEST_VERSION}
"""
IMAGE = "proactive-agent-sandbox:" + hashlib.sha256(DOCKERFILE.encode()).hexdigest()[:12]

LIMITS = {
    "network_mode": "none",
    "cap_drop": ["ALL"],
    "pids_limit": 128,
    "mem_limit": "256m",
}

_client = None
_image_lock = threading.Lock()


def _docker():
    # connect lazily so importing this module doesn't require a Docker daemon
    global _client
    if _client is None:
        import docker
        _client = docker.from_env()
    return _client


def ensure_image() -> str:
    """Build the sandbox image if this Docker daemon doesn't have it yet."""
    import docker
    with _image_lock:
        client = _docker()
        try:
            client.images.get(IMAGE)
        except docker.errors.ImageNotFound:
            print(f"  [Sandbox] Building {IMAGE} (one-time)...")
            client.images.build(fileobj=io.BytesIO(DOCKERFILE.encode()), tag=IMAGE, rm=True)
    return IMAGE


# ── package ──────────────────────────────────────────────────────────────

def find_repo_root(path: str) -> str:
    """Nearest ancestor holding a .git entry; else the file's own directory."""
    start = os.path.dirname(os.path.abspath(path))
    current = start
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return start
        current = parent


def _is_secret(name: str) -> bool:
    # .env, .env.local, .env.production ... never enter the sandbox,
    # whether or not the repo gitignores them
    return (name == ".env" or name.startswith(".env.")) and name != ".env.example"


def build_package(affected_file: str, test_file: str, new_content: str = None,
                  repo_root: str = None):
    """
    Copy the repo into a fresh temp dir, respecting the ignore rules, with
    affected_file replaced by new_content (if given) and test_file placed
    next to it. Returns (package_dir, test path relative to the package).
    Raises SandboxTooLarge, before copying anything, if the repo exceeds
    MAX_FILES files or MAX_MB megabytes.
    """
    affected_file = os.path.realpath(affected_file)
    root = os.path.realpath(repo_root or find_repo_root(affected_file))

    sources, total_bytes = [], 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not is_ignored_dir(d)]
        for name in files:
            src = os.path.join(dirpath, name)
            if _is_secret(name) or os.path.islink(src) or is_ignored(src, root):
                continue
            sources.append(src)
            total_bytes += os.path.getsize(src)
            if len(sources) > MAX_FILES:
                raise SandboxTooLarge(
                    f"repo {root} has more than {MAX_FILES} files to copy into the sandbox "
                    f"(limit SANDBOX_MAX_FILES={MAX_FILES})")
            if total_bytes > MAX_MB * 1024 * 1024:
                raise SandboxTooLarge(
                    f"repo {root} is larger than {MAX_MB} MB to copy into the sandbox "
                    f"(limit SANDBOX_MAX_MB={MAX_MB})")

    package = tempfile.mkdtemp(dir="/tmp", prefix="proactive-sandbox-")
    for src in sources:
        dst = os.path.join(package, os.path.relpath(src, root))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)

    rel = os.path.relpath(affected_file, root)
    target = os.path.join(package, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if new_content is not None:
        with open(target, "w") as f:
            f.write(new_content)
    elif not os.path.exists(target):
        shutil.copyfile(affected_file, target)

    test_rel = os.path.join(os.path.dirname(rel), os.path.basename(test_file))
    shutil.copyfile(test_file, os.path.join(package, test_rel))

    # the container runs without CAP_DAC_OVERRIDE, so the tree must be
    # world-readable for its root user to read files owned by another uid
    for dirpath, dirs, files in os.walk(package):
        os.chmod(dirpath, 0o755)
        for name in files:
            os.chmod(os.path.join(dirpath, name), 0o644)
    return package, test_rel


# ── run ──────────────────────────────────────────────────────────────────

def pytest_command(test_relpath: str, code_dir: str = CODE_DIR) -> list:
    # -c /dev/null and --noconftest: the repo's own pytest config and
    # conftest files may need plugins or deps the sandbox doesn't have
    return ["python", "-m", "pytest", test_relpath, "-v", "--tb=short",
            "-p", "no:cacheprovider", "--noconftest",
            "-c", "/dev/null", "--rootdir", code_dir]


def container_env(code_dir: str = CODE_DIR) -> dict:
    # repo root on sys.path so cross-folder absolute imports resolve
    return {"PYTHONPATH": code_dir, "PYTHONDONTWRITEBYTECODE": "1"}


def _is_timeout(exc) -> bool:
    import requests
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return True
    return isinstance(exc, requests.exceptions.ConnectionError) and "timed out" in str(exc).lower()


def run_pytest(package_dir: str, test_relpath: str, timeout: int = None) -> dict:
    """
    Run pytest on a package in a locked-down container. Always removes the
    container and the package. Returns {output, error, timed_out, exit_code};
    output is None if the container could not be run at all.
    """
    return run_command(package_dir, pytest_command(test_relpath), timeout=timeout)


def run_command(package_dir: str, command: list, timeout: int = None) -> dict:
    """run_pytest for any command (e.g. the bench's timing probe), same limits."""
    timeout = TIMEOUT_SECONDS if timeout is None else timeout
    container = None
    try:
        container = _docker().containers.run(
            image=ensure_image(),
            command=command,
            volumes={package_dir: {"bind": CODE_DIR, "mode": "ro"}},
            working_dir=CODE_DIR,
            environment=container_env(),
            detach=True,
            **LIMITS,
        )
        timed_out, exit_code = False, None
        try:
            exit_code = container.wait(timeout=timeout).get("StatusCode")
        except Exception as e:
            if not _is_timeout(e):
                raise
            timed_out = True
            container.kill()
        output = container.logs(stdout=True, stderr=True).decode("utf-8", "replace")
        if timed_out:
            output += f"\n[sandbox] killed after {timeout}s timeout\n"
        return {"output": output,
                "error": f"sandbox timed out after {timeout}s" if timed_out else None,
                "timed_out": timed_out, "exit_code": exit_code}
    except Exception as e:
        return {"output": None, "error": str(e), "timed_out": False, "exit_code": None}
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass
        shutil.rmtree(package_dir, ignore_errors=True)
