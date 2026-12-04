"""Probe selected reduction-predicate mutations, not a whole-project score."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import unit10_mutation_probe as probe

COMPARISONS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.In: ast.NotIn,
    ast.Is: ast.IsNot,
    ast.Eq: ast.NotEq,
    ast.Lt: ast.LtE,
}
Target = tuple[int, int, int]


def candidates(source: str) -> list[tuple[Target, ast.AST]]:
    tree = ast.parse(source)
    nodes: list[tuple[Target, ast.AST]] = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != "RiskValidator":
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "reduces_position":
                continue
            for node in ast.walk(method):
                if isinstance(node, ast.Compare):
                    nodes.extend(
                        ((node.lineno, node.col_offset, index), node)
                        for index, op in enumerate(node.ops)
                        if type(op) in COMPARISONS
                    )
                elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                    nodes.append(((node.lineno, node.col_offset, -1), node))
    return sorted(nodes, key=lambda item: item[0])


def mutate(source: str, target: Target) -> ast.Module:
    tree = ast.parse(source, filename=str(probe.SOURCE))

    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != "RiskValidator":
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "reduces_position":
                continue
            for node in ast.walk(method):
                if (getattr(node, "lineno", None), getattr(node, "col_offset", None)) != target[:2]:
                    continue
                if isinstance(node, ast.Compare) and 0 <= target[2] < len(node.ops):
                    op = node.ops[target[2]]
                    if type(op) in COMPARISONS:
                        node.ops[target[2]] = COMPARISONS[type(op)]()
                        return ast.fix_missing_locations(tree)
                if isinstance(node, ast.BinOp) and target[2] == -1 and isinstance(node.op, ast.Add):
                    node.op = ast.Sub()
                    return ast.fix_missing_locations(tree)
    raise ValueError(f"unknown mutation target: {target}")


def main() -> int:
    probe.TESTS = ("tests/unit/test_unit10_reduce_position_oracle.py",)
    probe.mutate = mutate
    if len(sys.argv) == 5 and sys.argv[1] == "--child":
        return probe.child(tuple(int(value) for value in sys.argv[2:]))
    if sys.argv[1:] == ["--baseline"]:
        return probe.child(None)
    if len(sys.argv) != 1:
        return 2
    targets = [target for target, _ in candidates(probe.SOURCE.read_text(encoding="utf-8"))]
    if not targets:
        print("ERROR: empty mutation inventory", file=sys.stderr)
        return 2

    def run(args: list[str]) -> str:
        try:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *args],
                cwd=probe.ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "timeout"
        return {0: "survived", 10: "killed"}.get(result.returncode, "error")

    if run(["--baseline"]) != "survived":
        print("ERROR: unmutated test suite failed", file=sys.stderr)
        return 2
    counts = dict.fromkeys(("killed", "survived", "timeout", "error"), 0)
    for target in targets:
        outcome = run(["--child", *(str(value) for value in target)])
        counts[outcome] += 1
        print(f"{outcome}: {target}", flush=True)
    print("total:", len(targets), ", ".join(f"{key}={value}" for key, value in counts.items()))
    return int(bool(counts["survived"] or counts["timeout"] or counts["error"]))


if __name__ == "__main__":
    raise SystemExit(main())
