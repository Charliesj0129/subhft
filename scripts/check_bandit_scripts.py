#!/usr/bin/env python3
"""Ratchet: no new bandit finding of medium or higher severity under scripts/ and tests/.

The commit hook runs bandit on every changed file, scripts and tests included, so a finding that `make bandit` and CI did not
report used to surface only at commit time. The old findings are counted per file and rule in
scripts/bandit_baseline.json; a count may only go down.

Exit 0 pass, 1 new findings, 2 bandit did not run. `--update-baseline` rewrites the counts.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

BASELINE = Path("scripts/bandit_baseline.json")


def scan(roots: list[str]) -> list[dict[str, Any]]:
    command = [sys.executable, "-m", "bandit", "-r", *roots, "-c", "pyproject.toml", "-ll", "-q", "-f", "json"]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    report = json.loads(done.stdout)
    if report["errors"]:
        raise OSError(f"files bandit could not read: {report['errors']}")
    findings: list[dict[str, Any]] = report["results"]
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--update-baseline", action="store_true", help="rewrite the counts")
    parser.add_argument("--root", nargs="+", default=["scripts", "tests"])
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    args = parser.parse_args(argv)
    missing = [root for root in args.root if not Path(root).exists()]
    if missing:
        print(f"no such directory: {missing}", file=sys.stderr)
        return 2
    try:
        findings = scan(args.root)
    except (json.JSONDecodeError, KeyError, OSError) as error:
        print(f"bandit gave no report for {args.root}: {error!r}", file=sys.stderr)
        return 2
    counts = Counter(f"{Path(finding['filename']).as_posix()} {finding['test_id']}" for finding in findings)
    if args.update_baseline:
        args.baseline.write_text(json.dumps(dict(sorted(counts.items())), indent=1) + "\n", encoding="utf-8")
        return 0
    allowed = json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline.exists() else {}
    grew = {key for key, count in counts.items() if count > allowed.get(key, 0)}
    for finding in findings:
        key = f"{Path(finding['filename']).as_posix()} {finding['test_id']}"
        if key in grew:
            place = f"{finding['filename']}:{finding['line_number']}"
            print(f"{place}: {finding['test_id']} {finding['issue_text']} ({allowed.get(key, 0)} allowed)")
    return 1 if grew else 0


if __name__ == "__main__":
    sys.exit(main())
