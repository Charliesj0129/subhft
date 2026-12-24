"""Run a command, keep its whole output in a file, and print only what a reader needs.

Passing: the last lines. Failing: every line that states a cause (pytest E/FAILED/ERROR lines, compiler and linter
locations, blocking findings; only the first line of each when they are many), or all of the output when it is short or no cause is recognised. Nothing is dropped
silently: the first line names the exit code, the number of lines and the file with the whole output.

Usage: python scripts/brief.py -- <command> [args...]
       python scripts/brief.py --diff [git diff args...]
FULL=1 or CI set: the command runs as if this script were not there. The exit code is always the command's own.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

LOG_DIR = Path(".runtime/brief")
KEEP_LOGS = 100
SHORT_CHARS = 3000
PASS_LINES = 2
LINE_CHARS = 300
MAX_CAUSES = 80
BLOCKING = re.compile(r"\[BLOCKING\]")
LOCATION = re.compile(r"^[\w./-]+:\d+(?::\d+)?: ")
FRAME = re.compile(r"^[\w./-]+:\d+: in ")
CAUSE = re.compile(
    LOCATION.pattern + r"|^E  |^(?:FAILED|ERROR|FAIL|Error|error)\b|\berror:|^\w*(?:Error|Exception|Exit)\b"
    r"|^make(?:\[\d+\])?: \*\*\*|^!!!|^Would reformat|\bTimeout\b"
)
NOISE = re.compile(r"Warning: |^warning: |: note: |^\s*$")


def _cut(line: str) -> str:
    return line if len(line) <= LINE_CHARS else f"{line[:LINE_CHARS]} ...[{len(line) - LINE_CHARS} more characters]"


def _cause_lines(lines: Sequence[str]) -> list[str]:
    """Every cause line, plus the indented source line that pytest and mypy print under a location."""
    found: list[str] = []
    after_location = False
    for line in lines:
        cause = bool(CAUSE.search(line)) and not NOISE.search(line)
        if cause or (after_location and line.startswith("    ")):
            found.append(line)
        after_location = cause and bool(LOCATION.match(line))
    return found


def _first_cause_of_each(causes: Sequence[str]) -> list[str]:
    """For a long list: drop pytest frames and the later E lines of a failure, keep every other cause."""
    kept: list[str] = []
    before = ""
    for line in causes:
        detail = line.startswith("    ") or bool(FRAME.search(line)) or (line[:2] == before[:2] == "E ")
        if not detail:
            kept.append(line)
        before = line
    return kept


def summary(text: str, code: int) -> list[str]:
    lines = text.splitlines()
    if code == 0:
        return [_cut(line) for line in lines if line.strip()][-PASS_LINES:]
    if len(text) <= SHORT_CHARS:
        return lines
    causes = [line for line in lines if BLOCKING.search(line)]
    causes = causes or _cause_lines(lines)
    if not causes:
        return ["(no known cause line; the last 60 lines follow)", *map(_cut, lines[-60:])]
    shown = causes
    if len(causes) > MAX_CAUSES:
        shown = _first_cause_of_each(causes)
        shown.append(f"({len(causes) - len(shown)} detail lines are only in the file)")
    return [*map(_cut, shown), *(_cut(line) for line in lines[-1:] if line not in shown)]


def _save(name: str, text: str) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{time.strftime('%m%d-%H%M%S')}-{os.getpid()}-{name}.log"
    path.write_text(text, encoding="utf-8")
    for old in sorted(LOG_DIR.glob("*.log"), key=lambda p: p.stat().st_mtime)[:-KEEP_LOGS]:
        old.unlink(missing_ok=True)
    return path


def _run(command: Sequence[str]) -> tuple[str, int]:
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    return done.stdout.decode("utf-8", errors="replace"), done.returncode


def _diff_summary(args: Sequence[str]) -> list[str]:
    changed = _run(["git", "diff", "--stat=140", *args])[0].splitlines()
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard"])[0].splitlines()
    return changed + [f" untracked, not in the patch: {name}" for name in untracked]


def _name(command: Sequence[str]) -> str:
    words = [Path(word).stem for word in command if not word.startswith("-") and word not in ("uv", "run", "python")]
    return re.sub(r"[^A-Za-z0-9_]+", "-", "-".join(words[:2]))[:40] or "run"


def main(argv: Sequence[str]) -> int:
    diff = argv[:1] == ["--diff"]
    command = ["git", "diff", *argv[1:]] if diff else list(argv[1:]) if argv[:1] == ["--"] else []
    if not command:
        print(__doc__, file=sys.stderr if argv[:1] != ["--help"] else sys.stdout)
        return 0 if argv[:1] == ["--help"] else 2
    if os.environ.get("CI") or os.environ.get("FULL"):
        return subprocess.run(command, check=False).returncode
    started = time.monotonic()
    try:
        text, code = _run(command)
    except OSError as error:
        print(f"cannot run {command[0]}: {error}", file=sys.stderr)
        return 127
    path = _save(_name(command), text)
    body = _diff_summary(argv[1:]) if diff and code == 0 else summary(text, code)
    count = len(text.splitlines())
    print(f"[brief] exit {code}, {time.monotonic() - started:.1f}s, {count} lines, whole output: {path}")
    print("\n".join(body))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
