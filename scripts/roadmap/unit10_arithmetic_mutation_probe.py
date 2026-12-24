"""Probe selected risk-check arithmetic; this is not an exhaustive mutation score."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import unit10_mutation_probe as probe

OPERATORS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.Add,
}
Target = tuple[str, int, int, int, int]


def mutations(source: str) -> list[Target]:
    result: list[Target] = []
    for cls in ast.parse(source).body:
        if not isinstance(cls, ast.ClassDef) or cls.name not in probe.CLASSES:
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "check":
                continue
            for node in ast.walk(method):
                if isinstance(node, ast.BinOp) and type(node.op) in OPERATORS:
                    assert node.end_lineno is not None and node.end_col_offset is not None
                    result.append((cls.name, node.lineno, node.col_offset, node.end_lineno, node.end_col_offset))
    return sorted(result)


def mutate(source: str, target: Target) -> ast.Module:
    tree = ast.parse(source, filename=str(probe.SOURCE))
    matches = 0
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != target[0]:
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "check":
                continue
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.BinOp)
                    and (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset) == target[1:]
                ):
                    node.op = OPERATORS[type(node.op)]()
                    matches += 1
    if matches != 1:
        raise ValueError(f"mutation must identify exactly one expression: {target}")
    return ast.fix_missing_locations(tree)


def main() -> int:
    probe.mutate = mutate
    probe.TESTS = (
        *probe.TESTS,
        "tests/unit/test_unit10_risk_limit_boundaries.py",
        "tests/unit/test_risk_review_followups.py::"
        "test_an_opening_order_before_the_first_mark_after_a_restore_does_not_latch_the_stop",
    )
    if len(sys.argv) == 7 and sys.argv[1] == "--child":
        return probe.child((sys.argv[2], *(int(value) for value in sys.argv[3:])))
    if len(sys.argv) == 2 and sys.argv[1] == "--baseline":
        return probe.child(None)
    if len(sys.argv) != 1:
        print("usage: unit10_arithmetic_mutation_probe.py", file=sys.stderr)
        return 2
    inventory = mutations(probe.SOURCE.read_text(encoding="utf-8"))
    if not inventory:
        print("ERROR: empty mutation inventory", file=sys.stderr)
        return 2

    def run(args: list[str]) -> str:
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *args],
                cwd=probe.ROOT,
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
    counts = dict.fromkeys(("killed", "survived", "timeout", "error"), 0)
    for target in inventory:
        outcome = run(["--child", *(str(value) for value in target)])
        counts[outcome] += 1
        print(f"{outcome}: {':'.join(str(value) for value in target)}", flush=True)
    print("total:", len(inventory), ", ".join(f"{key}={value}" for key, value in counts.items()))
    return int(bool(counts["timeout"] or counts["error"]))


if __name__ == "__main__":
    raise SystemExit(main())
