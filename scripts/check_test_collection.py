"""Fail when pytest cannot collect a test tree: any collection error is a finding (exit 1).

Collects tests/ as a whole, the tree `make test-all` runs. It holds every tree CI or the Makefile runs (unit,
integration, system, bench, benchmark) plus spec, e2e and stress. Collection starts from tests/, never from the repo
root: a bare `pytest` also sweeps src/ and imports any src module named `*_test.py` (src/hft_platform/risk/stress_test.py)
as a top-level test module, which collided with a test file of the same name. tests/research is skipped by the repo's
own `--ignore` addopt and is covered by `make research-check`.

Exit 0 clean, 1 collection errors (or pytest could not finish collecting), 2 usage error (unknown flag, missing path,
timeout).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TREES = ("tests",)
TIMEOUT_S = 900
TAIL_LINES = 40


def _error_lines(output: str) -> list[str]:
    return [line.strip() for line in output.splitlines() if line.strip().startswith("ERROR")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail on any pytest collection error across every test tree under tests/. "
            "Exit 0 clean, 1 collection errors, 2 usage error."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        default=list(DEFAULT_TREES),
        help="test paths to collect, relative to the repo root (default: tests)",
    )
    args = parser.parse_args(argv)
    targets = [str((ROOT / p).resolve()) for p in args.paths]
    missing = [p for p in targets if not Path(p).exists()]
    if missing:
        parser.error(f"test path does not exist: {', '.join(missing)}")

    command = [
        sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "--no-header",
        "--no-cov",
        "-p",
        "no:cacheprovider",
        *targets,
    ]
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        print(f"test collection timed out after {TIMEOUT_S}s", file=sys.stderr)
        return 2

    output = result.stdout + result.stderr
    errors = _error_lines(output)
    if errors:
        print(f"Test collection errors ({len(errors)}):")
        for line in errors:
            print(f"  {line}")
        print("FAIL: test collection has errors (blocking)")
        return 1
    if result.returncode != 0:
        print(f"FAIL: pytest exited {result.returncode} while collecting; last output lines:")
        for line in output.splitlines()[-TAIL_LINES:]:
            print(f"  {line}")
        return 1
    summary = [line for line in output.splitlines() if " collected" in line]
    print(f"Test collection OK ({summary[-1].strip() if summary else 'no summary line'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
