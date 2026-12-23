"""scripts/brief.py shortens output but never hides an exit code, a cause, or where the whole output is."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import brief

SCRIPT = Path(brief.__file__)
PADDING = "progress line that nobody needs\n" * 400


def _run(cwd: Path, code: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "FULL")} | extra
    command = [sys.executable, str(SCRIPT), "--", sys.executable, "-c", code]
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=30, check=False)


def _saved(done: subprocess.CompletedProcess[str], cwd: Path) -> str:
    return (cwd / done.stdout.splitlines()[0].rpartition("whole output: ")[2]).read_text()


def test_a_pass_prints_the_last_lines_and_saves_everything(tmp_path):
    done = _run(tmp_path, f"print({PADDING!r} + '12 passed')")
    assert done.returncode == 0
    assert done.stdout.splitlines()[-1] == "12 passed"
    assert len(done.stdout) < 300
    assert _saved(done, tmp_path).count("nobody needs") == 400


def test_the_exit_code_of_the_command_is_kept(tmp_path):
    done = _run(tmp_path, "raise SystemExit(7)")
    assert (done.returncode, "exit 7" in done.stdout) == (7, True)


@pytest.mark.parametrize("name", ["CI", "FULL"])
def test_ci_and_full_print_the_whole_output(tmp_path, name):
    done = _run(tmp_path, f"print({PADDING!r})", **{name: "1"})
    assert done.stdout.count("nobody needs") == 400
    assert not (tmp_path / brief.LOG_DIR).exists()


@pytest.mark.parametrize(
    "cause",
    [
        "E   AssertionError: assert 1 == 2",
        "FAILED tests/unit/test_x.py::test_y - ValueError: no",
        "ERROR tests/unit/test_x.py - ImportError: no module",
        "tests/unit/test_x.py:12: in test_y",
        "src/hft_platform/a.py:3: error: Incompatible types  [assignment]",
        "src/hft_platform/a.py:3:1: F821 Undefined name `x`",
        "Would reformat: src/hft_platform/a.py",
        "ModuleNotFoundError: No module named 'x'",
        "make: *** [Makefile:99: lint] Error 1",
    ],
)
def test_a_cause_in_the_middle_of_a_long_failure_is_shown(cause):
    assert cause in brief.summary(PADDING + cause + "\n" + PADDING, 1)


def test_the_source_line_under_a_location_is_shown():
    text = PADDING + "tests/unit/test_x.py:12: in test_y\n    assert price == 1\n" + PADDING
    assert "    assert price == 1" in brief.summary(text, 1)


def test_only_the_blocking_finding_is_shown_when_the_checker_marks_one():
    advice = "WARNING: [HFT-D003] src/a.py:1 — Broad except\n" * 200
    found = brief.summary(advice + "HIGH: [HFT-P004] src/b.py:2 — Float money [BLOCKING]\n" + advice + "FAILED: 1", 1)
    assert found == ["HIGH: [HFT-P004] src/b.py:2 — Float money [BLOCKING]", "FAILED: 1"]


def test_a_failure_with_no_known_cause_says_so_and_prints_its_end():
    found = brief.summary(PADDING + "something odd", 1)
    assert "no known cause" in found[0]
    assert found[-1] == "something odd"


def test_many_failures_keep_every_name_and_first_reason():
    blocks = "".join(
        f"tests/unit/test_x.py:{n}: in test_{n}\n    assert f({n})\nE   AssertionError: reason {n}\nE     more\n"
        for n in range(60)
    )
    names = "".join(f"FAILED tests/unit/test_x.py::test_{n}\n" for n in range(60))
    found = brief.summary(PADDING + blocks + PADDING + names, 1)
    assert {f"E   AssertionError: reason {n}" for n in range(60)} <= set(found)
    assert {f"FAILED tests/unit/test_x.py::test_{n}" for n in range(60)} <= set(found)
    assert "(180 detail lines are only in the file)" in found


def test_many_linter_findings_are_all_kept():
    lines = [f"src/a.py:{n}: error: bad" for n in range(200)]
    assert set(lines) <= set(brief.summary("\n".join(lines), 1))


def test_diff_prints_the_file_list_and_saves_the_patch(tmp_path):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    (tmp_path / "a.txt").write_text("one\n")
    for command in (["init", "-q"], ["add", "a.txt"], ["commit", "-qm", "first"]):
        subprocess.run([*git, *command], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("two\n")
    (tmp_path / "new.txt").write_text("three\n")
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "FULL")}
    command = [sys.executable, str(SCRIPT), "--diff"]
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30, check=True)
    assert "a.txt" in done.stdout and "+two" not in done.stdout
    assert "untracked, not in the patch: new.txt" in done.stdout
    assert "+two" in _saved(done, tmp_path)
