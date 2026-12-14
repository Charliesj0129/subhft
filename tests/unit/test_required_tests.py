"""A required pytest selection cannot turn green by skipping its checks."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "case,expected",
    [
        ("assert True", 0),
        ("pytest.skip('not yet')", 1),
        ("pytest.xfail('not yet')", 1),
        ("assert False", 1),
        ("xpass", 1),
        ("module_skip", 1),
        ("deselect", 1),
    ],
)
def test_required_selection_rejects_incomplete_runs(tmp_path, case, expected):
    (tmp_path / "test_baseline.py").write_text("def test_baseline(): assert True\n")
    body = f"def test_candidate(): {case}"
    if case == "xpass":
        body = "@pytest.mark.xfail\ndef test_candidate(): assert True"
    elif case == "module_skip":
        body = "pytest.skip('not available', allow_module_level=True)"
    elif case == "deselect":
        body = "def test_candidate(): assert True"
    (tmp_path / "test_candidate.py").write_text("import pytest\n" + body + "\n")
    args = ["-k", "baseline"] if case == "deselect" else []
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "scripts.required_tests",
            "-c",
            "/dev/null",
            "--noconftest",
            "-q",
            *args,
            str(tmp_path),
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    if expected and case != "assert False":
        assert "Required tests did not run normally" in result.stdout
