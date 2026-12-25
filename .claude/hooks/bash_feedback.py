#!/usr/bin/env python3
"""PostToolUse[Bash]: give files changed by a shell command the feedback that Edit and Write already get.
Advisory: NEVER blocks (fail-open). The changed files come from git and their timestamps, not from the
command text. The first call of a session only records what is already modified. A command that touches
more than MAX_FILES files, such as a merge, is recorded and not checked."""

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from hook_common import event_cwd, project_root, read_event, warn

STATE_DIR = ".runtime/bash_feedback"
MAX_FILES = 12
BUDGET_S = 100
TEST_TIP = (
    "`make test-changed` runs the unit tests that import what you changed; for each failure it says whether the code "
    "fails the same way without your change, so there is no need to stash."
)
PER_FILE = ("discipline_feedback.py", "comment_feedback.py")
WHOLE_TREE = "type_feedback.py"
REGISTRIES = {
    "tests/unit/": ["scripts/critical_tests.py", "check"],
    "research/tools/": ["-m", "research.factory", "audit", "--fail-on-warning"],
}


def _dirty(root: str) -> dict[str, tuple[str, list[int]]]:
    """Modified and new Python files: path -> (git status, [mtime, size])."""
    listing = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"],
        capture_output=True,
        text=True,
        timeout=20,
        cwd=root,
        check=True,
    ).stdout
    found = {}
    for entry in listing.split("\0"):
        path = entry[3:]
        full = os.path.join(root, path)
        if path.endswith(".py") and os.path.isfile(full):
            stat = os.stat(full)
            found[path] = (entry[:2], [stat.st_mtime_ns, stat.st_size])
    return found


def _changed(root: str, session: str) -> dict[str, str]:
    """Files whose content time or size moved since the previous call of this session: path -> git status."""
    dirty = _dirty(root)
    state = os.path.join(root, STATE_DIR, re.sub(r"\W", "_", session) + ".json")
    try:
        with open(state, encoding="utf-8") as handle:
            before = json.load(handle)
    except (OSError, ValueError):
        before = None
    os.makedirs(os.path.dirname(state), exist_ok=True)
    with open(state, "w", encoding="utf-8") as handle:
        json.dump({path: stamp for path, (_, stamp) in dirty.items()}, handle)
    if before is None:
        return {}
    return {path: status for path, (status, stamp) in dirty.items() if before.get(path) != stamp}


def _first_platform_edit(root: str, session: str, changed: dict[str, str]) -> bool:
    if not any(path.startswith("src/hft_platform/") for path in changed):
        return False
    try:
        with open(os.path.join(root, STATE_DIR, re.sub(r"\W", "_", session) + ".tip"), "x", encoding="utf-8"):
            return True
    except OSError:
        return False


def _run(argv: list[str], root: str, stdin: str = "") -> str:
    """What the check reported, or nothing when it passed or could not run."""
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=BUDGET_S, cwd=root)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (done.stderr if stdin else done.stdout or done.stderr)[-1500:].strip() if done.returncode else ""


def _checks(root: str, changed: dict[str, str]) -> list[tuple[list[str], str]]:
    hooks = os.path.dirname(os.path.abspath(__file__))
    python = os.path.join(root, ".venv/bin/python")
    platform = [path for path in changed if path.startswith("src/hft_platform/")]
    pairs = [(hook, path) for path in changed for hook in PER_FILE] + [(WHOLE_TREE, path) for path in platform[:1]]
    checks = [
        (
            [sys.executable, os.path.join(hooks, hook)],
            json.dumps({"cwd": root, "tool_input": {"file_path": os.path.join(root, path)}}),
        )
        for hook, path in pairs
    ]
    new = [path for path, status in changed.items() if status in ("??", "A ", "AM")]
    for prefix, command in REGISTRIES.items():
        if os.path.exists(python) and any(path.startswith(prefix) for path in new):
            checks.append(([python, *command], ""))
    return checks


def main() -> None:
    event = read_event()
    root = project_root(event_cwd(event))
    try:
        changed = _changed(root, str(event.get("session_id") or "none"))
    except (OSError, subprocess.SubprocessError):
        sys.exit(0)
    if not changed or len(changed) > MAX_FILES:
        sys.exit(0)
    with ThreadPoolExecutor(4) as pool:
        reports = [
            text for text in pool.map(lambda check: _run(check[0], root, check[1]), _checks(root, changed)) if text
        ]
    if _first_platform_edit(root, str(event.get("session_id") or "none"), changed):
        reports.append(TEST_TIP)
    if reports:
        warn("[feedback on files this command changed]\n" + "\n".join(reports))
    sys.exit(0)


main()
