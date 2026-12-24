"""Behavior tests for the comment_feedback PostToolUse hook (.claude/hooks/comment_feedback.py).

The hook runs as a subprocess (stdin JSON -> exit code), the way the harness invokes it.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / ".claude" / "hooks"
CHECKER = ROOT / "scripts" / "check_comment_ratchet.py"
EDITED = "src/hft_platform/x.py"


def run_hook(event: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(HOOKS / "comment_feedback.py")],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=25,
        env=os.environ.copy(),
    )


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _ratchet_repo(tmp_path: Path, baseline: dict[str, int]) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_comment_ratchet.py").write_text(CHECKER.read_text())
    (tmp_path / "scripts/comment_baseline.json").write_text(json.dumps(baseline))
    (tmp_path / EDITED).parent.mkdir(parents=True)
    (tmp_path / EDITED).write_text("# kept\nx = 1\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "c")


def _edit(tmp_path: Path, rel: str) -> dict:
    return {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / rel)}}


def test_comment_feedback_skips_non_python_and_unscanned_files(tmp_path):
    assert run_hook(_edit(tmp_path, "docs/note.md"), tmp_path).returncode == 0
    assert run_hook(_edit(tmp_path, "tests/unit/test_x.py"), tmp_path).returncode == 0


def test_comment_feedback_fails_open_when_checker_missing(tmp_path):
    _git(tmp_path, "init", "-q")
    assert run_hook(_edit(tmp_path, EDITED), tmp_path).returncode == 0


def test_comment_feedback_relays_checker_findings(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_comment_ratchet.py").write_text(
        "import sys\nprint('src/hft_platform/x.py:2: # sneaky')\nsys.exit(1)\n"
    )
    r = run_hook(_edit(tmp_path, EDITED), tmp_path)
    assert r.returncode == 2 and "# sneaky" in r.stderr


def test_comment_feedback_names_the_comment_an_edit_added_and_not_the_old_ones(tmp_path):
    _ratchet_repo(tmp_path, {EDITED: 1})
    (tmp_path / EDITED).write_text("# kept\nx = 1\ny = 2  # annotation\n")
    r = run_hook(_edit(tmp_path, EDITED), tmp_path)
    assert r.returncode == 2
    assert "src/hft_platform/x.py:3: # annotation" in r.stderr and "kept" not in r.stderr


def test_comment_feedback_is_silent_when_the_edit_adds_no_comment(tmp_path):
    _ratchet_repo(tmp_path, {EDITED: 1})
    (tmp_path / EDITED).write_text("# kept\nx = 1\ny = 2\n")
    r = run_hook(_edit(tmp_path, EDITED), tmp_path)
    assert (r.returncode, r.stderr) == (0, "")


def test_comment_feedback_reports_a_comment_in_a_file_the_baseline_does_not_know(tmp_path):
    _ratchet_repo(tmp_path, {EDITED: 1})
    (tmp_path / "scripts/new_tool.py").write_text("x = 1  # why\n")
    r = run_hook(_edit(tmp_path, "scripts/new_tool.py"), tmp_path)
    assert r.returncode == 2 and "scripts/new_tool.py:1: # why" in r.stderr


def test_comment_feedback_is_registered_for_edits_and_writes():
    settings = json.loads((HOOKS.parent / "settings.json").read_text())
    matchers = [
        m["matcher"]
        for m in settings["hooks"]["PostToolUse"]
        if any("comment_feedback.py" in h["command"] for h in m["hooks"])
    ]
    assert {t for m in matchers for t in m.split("|")} >= {"Edit", "Write"}
