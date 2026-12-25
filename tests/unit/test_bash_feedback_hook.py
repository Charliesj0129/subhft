"""Behavior tests for the bash_feedback PostToolUse hook: a file changed by a shell command gets the edit feedback."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "bash_feedback.py"
CHECKER = ROOT / "scripts" / "check_comment_ratchet.py"
EDITED = "src/hft_platform/x.py"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _after_bash(cwd: Path, session: str = "s1") -> subprocess.CompletedProcess:
    event = {"session_id": session, "tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": "true"}}
    return subprocess.run(
        [sys.executable, str(HOOK)], input=json.dumps(event), capture_output=True, text=True, cwd=cwd, timeout=25
    )


def _repo(tmp_path: Path) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_comment_ratchet.py").write_text(CHECKER.read_text())
    (tmp_path / "scripts/comment_baseline.json").write_text("{}")
    (tmp_path / EDITED).parent.mkdir(parents=True)
    (tmp_path / EDITED).write_text("x = 1\n")
    (tmp_path / ".gitignore").write_text(".runtime/\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")


def test_file_changed_by_a_shell_command_gets_feedback_once(tmp_path):
    _repo(tmp_path)
    assert _after_bash(tmp_path).returncode == 0
    (tmp_path / EDITED).write_text("# sneaky\nx = 1\n")
    first = _after_bash(tmp_path)
    assert first.returncode == 2 and "sneaky" in first.stderr
    assert _after_bash(tmp_path).returncode == 0


def test_the_related_test_command_is_named_once_at_the_first_platform_edit(tmp_path):
    _repo(tmp_path)
    _after_bash(tmp_path)
    (tmp_path / EDITED).write_text("x = 2\n")
    assert "make test-changed" in _after_bash(tmp_path).stderr
    (tmp_path / EDITED).write_text("x = 33\n")
    assert _after_bash(tmp_path).returncode == 0


def test_files_already_modified_when_the_session_starts_are_not_reported(tmp_path):
    _repo(tmp_path)
    (tmp_path / EDITED).write_text("# someone else's work\nx = 1\n")
    assert _after_bash(tmp_path).returncode == 0
    assert _after_bash(tmp_path, session="s2").returncode == 0


def test_command_that_touches_many_files_is_recorded_and_not_checked(tmp_path):
    _repo(tmp_path)
    assert _after_bash(tmp_path).returncode == 0
    for number in range(13):
        (tmp_path / f"src/hft_platform/m{number}.py").write_text("# many\n")
    assert _after_bash(tmp_path).returncode == 0
    (tmp_path / EDITED).write_text("# one\n")
    after = _after_bash(tmp_path)
    assert after.returncode == 2 and "# one" in after.stderr and "# many" not in after.stderr


def test_new_unit_test_is_checked_against_the_critical_test_registry(tmp_path):
    _repo(tmp_path)
    assert _after_bash(tmp_path).returncode == 0
    (tmp_path / "scripts/critical_tests.py").write_text(
        "import sys\nprint('test_new.py is unclassified')\nsys.exit(1)\n"
    )
    (tmp_path / ".venv/bin").mkdir(parents=True)
    os.symlink(sys.executable, tmp_path / ".venv/bin/python")
    (tmp_path / "tests/unit").mkdir(parents=True)
    (tmp_path / "tests/unit/test_new.py").write_text("x = 1\n")
    after = _after_bash(tmp_path)
    assert after.returncode == 2 and "test_new.py is unclassified" in after.stderr


def test_hook_is_silent_outside_a_repository(tmp_path):
    assert _after_bash(tmp_path).returncode == 0


def test_settings_run_the_hook_after_bash():
    settings = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8"))
    after_bash = [entry for entry in settings["hooks"]["PostToolUse"] if entry["matcher"] == "Bash"]
    assert any("bash_feedback.py" in hook["command"] for entry in after_bash for hook in entry["hooks"])
