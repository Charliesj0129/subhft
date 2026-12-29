"""The type-check hook reports an error once, also in a file that calls the edited one, and never blocks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / ".claude/hooks/type_feedback.py"
EDITED = "src/hft_platform/core/pricing.py"
CALLER = 'src/hft_platform/risk/engine.py:{line}: error: "Codec" has no attribute "scale"  [attr-defined]'


@pytest.fixture()
def checkout(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / EDITED).parent.mkdir(parents=True)
    (tmp_path / EDITED).write_text("")
    return tmp_path


def _daemon(checkout: Path, output: str, code: int = 1) -> None:
    binary = checkout / ".venv/bin/dmypy"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(f"#!{sys.executable}\nprint({output!r})\nraise SystemExit({code})\n")
    binary.chmod(0o755)


def _edit(checkout: Path, path: str = EDITED) -> subprocess.CompletedProcess[str]:
    event = {"tool_input": {"file_path": path}, "cwd": str(checkout)}
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_PROJECT_DIR"}
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(event),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_an_error_in_a_caller_is_reported_once_even_when_its_line_moves(checkout):
    _daemon(checkout, CALLER.format(line=9))
    first = _edit(checkout)
    assert first.returncode == 2
    assert "src/hft_platform/risk/engine.py:9:" in first.stderr
    _daemon(checkout, CALLER.format(line=12))
    assert (_edit(checkout).returncode, _edit(checkout).stderr) == (0, "")


def test_an_error_that_was_fixed_and_comes_back_is_reported_again(checkout):
    _daemon(checkout, CALLER.format(line=9))
    _edit(checkout)
    _daemon(checkout, "", code=0)
    assert _edit(checkout).returncode == 0
    _daemon(checkout, CALLER.format(line=9))
    assert _edit(checkout).returncode == 2


def test_an_error_only_the_daemon_reports_is_left_out(checkout):
    _daemon(checkout, 'src/hft_platform/a.py:1: error: Need type annotation for "x"  [var-annotated]')
    assert _edit(checkout).returncode == 0


@pytest.mark.parametrize("path", ["tests/unit/test_x.py", "docs/a.md", "src/hft_platform/a.yaml"])
def test_a_file_outside_the_platform_is_not_checked(checkout, path):
    _daemon(checkout, CALLER.format(line=9))
    assert _edit(checkout, path).returncode == 0


def test_a_checkout_without_the_daemon_and_a_crashed_daemon_are_silent(checkout):
    assert _edit(checkout).returncode == 0
    _daemon(checkout, "Daemon crashed!", code=2)
    assert (_edit(checkout).returncode, _edit(checkout).stderr) == (0, "")
