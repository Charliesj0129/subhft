"""Measure a bounded risk-validator comparison-boundary mutation sample.

This supplements, rather than replaces, the logical-negation probe. It is not
an exhaustive mutation score or a classification of equivalent mutants.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import unit10_mutation_probe as probe
from unit10_mutation_probe import ROOT, SOURCE, child, mutations

BOUNDARIES: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
}


def main() -> int:
    probe.OPPOSITES = BOUNDARIES
    probe.TESTS = (*probe.TESTS, "tests/unit/test_unit10_risk_limit_boundaries.py")
    if len(sys.argv) == 6 and sys.argv[1] == "--child":
        return child((sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])))
    if len(sys.argv) == 2 and sys.argv[1] == "--baseline":
        return child(None)
    if len(sys.argv) != 1:
        print("usage: unit10_boundary_mutation_probe.py", file=sys.stderr)
        return 2
    inventory = mutations(SOURCE.read_text(encoding="utf-8"))
    if not inventory:
        print("ERROR: empty mutation inventory", file=sys.stderr)
        return 2

    def run(args: list[str]) -> str:
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *args],
                cwd=ROOT,
                env=os.environ.copy(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
        return {0: "survived", 10: "killed"}.get(result.returncode, "error")

    baseline = run(["--baseline"])
    if baseline != "survived":
        print(f"ERROR: unmutated test suite: {baseline}", file=sys.stderr)
        return 2
    counts = {"killed": 0, "survived": 0, "timeout": 0, "error": 0}
    for cls_name, line, column, index in inventory:
        outcome = run(["--child", cls_name, str(line), str(column), str(index)])
        counts[outcome] += 1
        print(f"{outcome}: {cls_name}:{line}:{column}:{index}", flush=True)
    print("total:", len(inventory), ", ".join(f"{key}={value}" for key, value in counts.items()))
    return int(bool(counts["timeout"] or counts["error"]))


if __name__ == "__main__":
    raise SystemExit(main())
