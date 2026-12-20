#!/usr/bin/env python3
"""PostToolUse[Edit|Write]: run the comment ratchet on the edited Python file.
Advisory: NEVER blocks (fail-open); the comment lines this edit added come back to
the model via stderr instead of surfacing at `make check`."""

import os
import subprocess
import sys

from hook_common import event_cwd, project_root, read_event, warn

SCANNED = ("src/", "research/", "scripts/", ".claude/hooks/")


def main() -> None:
    e = read_event()
    path = (e.get("tool_input") or {}).get("file_path") or ""
    if not path.endswith(".py"):
        sys.exit(0)
    cwd = event_cwd(e)
    root = project_root(cwd)
    rel = os.path.relpath(path if os.path.isabs(path) else os.path.join(cwd, path), root)
    if not rel.startswith(SCANNED):
        sys.exit(0)
    checker = os.path.join(root, "scripts/check_comment_ratchet.py")
    if not os.path.exists(checker):
        sys.exit(0)
    try:
        r = subprocess.run(
            [sys.executable, checker, "--files", rel],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=root,
        )
    except Exception:
        sys.exit(0)
    if r.returncode != 0:
        warn(f"[comment-ratchet] new '#' comments in {rel}:\n{(r.stdout or r.stderr)[-1500:]}")
    sys.exit(0)


main()
