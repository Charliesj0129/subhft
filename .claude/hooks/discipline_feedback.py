#!/usr/bin/env python3
"""PostToolUse[Edit|Write]: run the AST discipline gate on the edited platform file.
Advisory: NEVER blocks (fail-open); findings return to the model via stderr so
hot-path law violations surface immediately instead of at `make check`."""

import os
import subprocess
import sys

from hook_common import event_cwd, read_event, warn


def main() -> None:
    e = read_event()
    path = (e.get("tool_input") or {}).get("file_path") or ""
    if "src/hft_platform/" not in path or not path.endswith(".py"):
        sys.exit(0)
    target = path if os.path.isabs(path) else os.path.join(event_cwd(e), path)
    root = target.rpartition("src/hft_platform/")[0]
    checker = os.path.join(root, "scripts/check_discipline.py")
    if not os.path.exists(checker):
        sys.exit(0)  # fail-open outside the repo
    try:
        r = subprocess.run(
            [sys.executable, checker, "--files", os.path.relpath(target, root)],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=root,
        )
    except Exception:
        sys.exit(0)  # fail-open: advisory hook never blocks work
    if r.returncode != 0:
        warn(f"[discipline] check_discipline flagged {path}:\n{(r.stdout or r.stderr)[-1500:]}")
    sys.exit(0)


main()
