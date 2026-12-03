"""`integration` tests are registered, excluded by default, and selectable with -m."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = "tests/test_integration_services.py"


def _collect(*extra):
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         *extra, TARGET],
        cwd=ROOT, capture_output=True, text=True)
    return out.stdout + out.stderr


def test_integration_tests_are_excluded_by_default():
    out = _collect()
    assert "3 deselected" in out
    assert "::test_" not in out


def test_integration_tests_run_when_selected():
    out = _collect("-m", "integration")
    assert out.count("::test_") == 3
    assert "deselected" not in out


def test_unregistered_markers_are_rejected(tmp_path):
    bad = tmp_path / "test_typo.py"
    bad.write_text("import pytest\n\n@pytest.mark.intgration\ndef test_x():\n    pass\n")
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "-c", os.path.join(ROOT, "pytest.ini"), "--rootdir", ROOT, str(bad)],
        cwd=ROOT, capture_output=True, text=True)
    assert out.returncode != 0
    assert "intgration" in out.stdout + out.stderr
