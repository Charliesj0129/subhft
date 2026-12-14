#!/usr/bin/env python3
"""Conventional-commit subject check (pre-commit `commit-msg` stage).

Accepted types are the project's list; merge, revert, fixup! and squash!
subjects pass untouched. Exit 0 pass, 1 bad subject, 2 usage error.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

TYPES = ("feat", "fix", "perf", "refactor", "docs", "test", "chore", "ci", "alpha", "build", "style", "revert")
_SUBJECT = re.compile(rf"^(?:{'|'.join(TYPES)})(?:\([\w./-]+\))?!?: \S")
_EXEMPT = re.compile(r"^(?:Merge |Revert \"|fixup! |squash! |amend! )")


def subject_ok(message: str) -> bool:
    lines = [ln for ln in message.splitlines() if ln.strip() and not ln.startswith("#")]
    if not lines:
        return False
    return bool(_SUBJECT.match(lines[0]) or _EXEMPT.match(lines[0]))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("message_file", type=Path, help="path git passes to the commit-msg hook")
    args = p.parse_args(argv)
    try:
        text = args.message_file.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"commit-msg: cannot read {args.message_file}: {exc}", file=sys.stderr)
        return 2
    if subject_ok(text):
        return 0
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    print(f"commit-msg: subject {first!r} is not '<type>(<scope>): <summary>' with type in {', '.join(TYPES)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
