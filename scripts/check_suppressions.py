#!/usr/bin/env python3
"""Ratchet: no new `# noqa` / `# type: ignore` without a written reason.

A suppression has a reason when free text follows its code list on the same
line, e.g. `# noqa: PLC0415  # lazy import keeps startup fail-closed` or
`# type: ignore[assignment] - numpy stub gap`. Existing reasonless ones are
counted per file in scripts/suppression_baseline.json; a file may only go down.

Exit 0 pass, 1 a file has more reasonless suppressions than its baseline,
2 usage error. `--update-baseline` rewrites the baseline to the current counts
(the diff is what a reviewer reads).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BASELINE = Path("scripts/suppression_baseline.json")
ROOT = Path("src/hft_platform")
_REASONLESS = re.compile(r"#\s*(?:noqa|type:\s*ignore)(?:\[[^\]]*\]|:\s*[A-Z0-9]+(?:\s*,\s*[A-Z0-9]+)*)?\s*$")


def count(root: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for py in sorted(root.rglob("*.py")):
        n = sum(1 for line in py.read_text(encoding="utf-8", errors="replace").splitlines() if _REASONLESS.search(line))
        if n:
            out[py.as_posix()] = n
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--update-baseline", action="store_true", help="rewrite the baseline to current counts")
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--baseline", type=Path, default=BASELINE)
    args = p.parse_args(argv)
    if not args.root.is_dir():
        print(f"suppressions: {args.root} not found; run from the repo root", file=sys.stderr)
        return 2
    current = count(args.root)
    if args.update_baseline:
        args.baseline.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n")
        print(f"suppressions: baseline rewritten ({sum(current.values())} in {len(current)} files)")
        return 0
    base = json.loads(args.baseline.read_text()) if args.baseline.exists() else {}
    grew = {f: (n, base.get(f, 0)) for f, n in current.items() if n > base.get(f, 0)}
    for f, (n, b) in sorted(grew.items()):
        print(
            f"{f}: {n} noqa/type-ignore markers without a reason, {b} allowed. A marker without one hides the finding and "
            "why it was accepted. Fix the cause; if that is not possible write '# noqa: E402 - <reason>'"
        )
    shrunk = sorted(f for f, b in base.items() if current.get(f, 0) < b)
    if shrunk:
        print(f"suppressions: {len(shrunk)} file(s) below baseline; run --update-baseline to lock the gain")
    return 1 if grew else 0


if __name__ == "__main__":
    sys.exit(main())
