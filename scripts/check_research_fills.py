"""Flag direct midpoint fills and uncapped per-order volume/depth estimates in research Python.

The checks use local expression shapes and explicit fill names. They cannot certify a
simulator or follow prices through aliases. Use --files for ignored scratch scripts.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRICE = re.compile(r"(entry|exit|fill|execution|exec)_(price|px)(_pts)?")
MID = {"mid", "mids", "mid_price", "mid_prices", "midprice", "mid_px"}
CHANCE = {"p_fill", "fill_probability", "fill_prob", "expected_fills"}
REMEDY = {
    "F001": "Using the midpoint as a fill hides the spread. Use executable quotes or a fill simulator. "
    "Keep midpoint marks in a separate field.",
    "F003": "Volume divided by queue depth can exceed one. Bound each order's fill chance before summing. "
    "Keep raw volume ratios as separate features.",
}


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            return node.slice.value
        return _name(node.value)
    if isinstance(node, ast.Call) and _name(node.func) in {"float", "int", "float64"} and len(node.args) == 1:
        return _name(node.args[0])
    return ""


def _mid(node: ast.expr) -> bool:
    if isinstance(node, ast.IfExp):
        return _mid(node.body) or _mid(node.orelse)
    if isinstance(node, ast.BinOp):
        for pair, factor in ((node.left, node.right), (node.right, node.left)):
            halved = isinstance(factor, ast.Constant) and (
                (isinstance(node.op, ast.Mult) and factor.value == 0.5)
                or (isinstance(node.op, ast.Div) and factor is node.right and factor.value == 2)
            )
            if halved and isinstance(pair, ast.BinOp) and isinstance(pair.op, ast.Add):
                sides = {_name(part).removeprefix("best_") for part in (pair.left, pair.right)}
                return sides == {"ask", "bid"}
    return _name(node) in MID


def _uncapped(node: ast.expr) -> bool:
    if isinstance(node, ast.Call) and _name(node.func) == "sum" and node.args:
        items = node.args[0]
        if isinstance(items, ast.GeneratorExp | ast.ListComp):
            return _uncapped(items.elt)
    if isinstance(node, ast.Call) and _name(node.func) in {"min", "minimum"} and len(node.args) == 2:
        if any(
            isinstance(a, ast.Constant) and isinstance(a.value, int | float) and 0 <= a.value <= 1 for a in node.args
        ):
            return False
        return any(_uncapped(a) for a in node.args)
    if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
        return False
    depth = node.right
    if isinstance(depth, ast.Call) and _name(depth.func) == "max" and depth.args:
        depth = depth.args[0]
    return _name(node.left) in {"volume", "vol", "trades", "traded"} and _name(depth) in {
        "queue",
        "queue_ahead",
        "depth",
        "queue_depth",
        "qd",
    }


def findings(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    found: set[tuple[int, str]] = set()

    def check(name: str, value: ast.expr) -> None:
        if PRICE.fullmatch(name) and _mid(value):
            found.add((value.lineno, "F001"))
        if name in CHANCE and _uncapped(value):
            found.add((value.lineno, "F003"))

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                check(_name(target), node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            check(_name(node.target), node.value)
        elif isinstance(node, ast.keyword) and node.arg:
            check(node.arg, node.value)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for stmt in node.body:
                if isinstance(stmt, ast.Return) and stmt.value is not None:
                    check(node.name, stmt.value)
    return sorted(found)


def research_files() -> list[Path]:
    names = subprocess.check_output(
        ["git", "ls-files", "-z", "-co", "--exclude-standard", "--", "research"], cwd=ROOT, text=True
    )
    files = {Path(name) for name in names.split("\0") if name.endswith(".py")}
    return sorted(ROOT / path for path in files if "tests" not in path.parts and (ROOT / path).is_file())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", nargs="+", type=Path, help="check these Python files instead of the research tree")
    args = parser.parse_args(argv)
    try:
        files = args.files or research_files()
        if not files:
            raise ValueError("no research Python files found")
        count = 0
        for path in files:
            if path.suffix != ".py" or path.is_symlink():
                raise ValueError(f"expected a Python source file at {path}")
            label = path.relative_to(ROOT) if path.is_relative_to(ROOT) else path
            for line, rule in findings(path.read_text(encoding="utf-8")):
                sys.stdout.write(f"{label}:{line}: {rule} {REMEDY[rule]}\n")
                count += 1
    except (OSError, SyntaxError, ValueError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"research-fills: cannot check {exc}\n")
        return 2
    sys.stdout.write(f"research-fills: {count} findings in {len(files)} files\n")
    return int(count > 0)


if __name__ == "__main__":
    sys.exit(main())
