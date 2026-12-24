#!/usr/bin/env python3
"""PostToolUse[Edit|Write]: type-check the platform right after an edit, with a mypy daemon per checkout.
Advisory: NEVER blocks (fail-open). It reports an error once, when it first appears, also in files that
call the edited one. The daemon stops by itself after 10 idle minutes; it holds about 600 MB."""

import json
import os
import re
import subprocess
import sys

from hook_common import event_cwd, project_root, read_event, warn

STATE = ".runtime/type_feedback.json"
DAEMON_STATUS = ".runtime/dmypy.json"
DAEMON_ONLY = "[var-annotated]"
ERROR = re.compile(r"^(\S+?):(\d+): error: (.*)$")
IDLE_S = "600"
FIRST_RUN_BUDGET_S = 90
MAX_SHOWN = 20


def _errors(root: str) -> list[tuple[str, str, str]] | None:
    """Errors of the daemon, or None when it gave no answer. It asks for more annotations than make typecheck."""
    daemon = os.path.join(root, ".venv/bin/dmypy")
    if not os.path.exists(daemon):
        return None
    os.makedirs(os.path.join(root, os.path.dirname(DAEMON_STATUS)), exist_ok=True)
    options = ["--no-pretty", "--no-error-summary", "--hide-error-context"]
    done = subprocess.run(
        [daemon, "--status-file", DAEMON_STATUS, "run", "--timeout", IDLE_S, "--", *options],
        capture_output=True,
        text=True,
        timeout=FIRST_RUN_BUDGET_S,
        cwd=root,
    )
    if done.returncode not in (0, 1):
        return None
    found = [match.groups() for match in map(ERROR.match, done.stdout.splitlines()) if match]
    return [error for error in found if not error[2].endswith(DAEMON_ONLY)]


def _remember(root: str, errors: list[tuple[str, str, str]]) -> set[tuple[str, str]]:
    """Store the errors of this run and return those of the run before, without line numbers: edits move lines."""
    path = os.path.join(root, STATE)
    try:
        with open(path, encoding="utf-8") as handle:
            before = {(file, text) for file, text in json.load(handle)}
    except (OSError, ValueError):
        before = set()
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(sorted({(file, text) for file, _, text in errors}), handle)
    return before


def main() -> None:
    event = read_event()
    path = (event.get("tool_input") or {}).get("file_path") or ""
    target = os.path.join(event_cwd(event), path)
    root = project_root(os.path.dirname(target))
    if not path.endswith(".py") or not os.path.relpath(target, root).startswith("src/hft_platform/"):
        sys.exit(0)
    try:
        errors = _errors(root)
        if errors is None:
            sys.exit(0)
        before = _remember(root, errors)
    except (OSError, subprocess.SubprocessError):
        sys.exit(0)
    new = [error for error in errors if (error[0], error[2]) not in before]
    if new:
        shown = "\n".join(f"{file}:{line}: {text}" for file, line, text in new[:MAX_SHOWN])
        more = f"\n({len(new) - MAX_SHOWN} more: make typecheck)" if len(new) > MAX_SHOWN else ""
        old = len(errors) - len(new)
        warn(f"[types] {len(new)} new mypy error(s) after this edit ({old} reported before):\n{shown}{more}")
    sys.exit(0)


main()
