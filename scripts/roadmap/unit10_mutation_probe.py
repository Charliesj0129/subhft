"""Run an isolated, bounded comparison-mutation probe of six risk validators.

This is not a whole-project mutation score or a killability classification.
Each mutant runs the existing validator tests in a separate Python process;
the source tree is never modified. Survivors may be equivalent or untested.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src/hft_platform/risk/validators.py"
TESTS = (
    "tests/unit/test_risk_validators.py",
    "tests/unit/test_unit10_risk_price_band.py",
    "tests/unit/test_per_symbol_notional.py",
    "tests/unit/test_risk_validators_comprehensive.py",
    "tests/unit/test_risk_reduce_only_bypass.py",
    "tests/unit/test_daily_loss_enhanced.py",
    "tests/unit/test_intraday_pnl_watermark.py",
    "tests/unit/test_unit10_loss_stale_boundary.py",
    "tests/unit/test_expiry_guard.py",
)
CLASSES = frozenset(
    {
        "PriceBandValidator",
        "MaxNotionalValidator",
        "PositionLimitValidator",
        "PerSymbolNotionalValidator",
        "DailyLossLimitValidator",
        "ExpiringContractValidator",
    }
)
OPPOSITES: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}


def mutations(source: str) -> list[tuple[str, int, int, int]]:
    tree = ast.parse(source)
    result: list[tuple[str, int, int, int]] = []
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name not in CLASSES:
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "check":
                continue
            for node in ast.walk(method):
                if isinstance(node, ast.Compare):
                    result.extend(
                        (cls.name, node.lineno, node.col_offset, i)
                        for i, op in enumerate(node.ops)
                        if type(op) in OPPOSITES
                    )
    return sorted(result)


def mutate(source: str, target: tuple[str, int, int, int]) -> ast.Module:
    tree = ast.parse(source, filename=str(SOURCE))
    cls_name, line, column, index = target
    matches = 0
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != cls_name:
            continue
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef) or method.name != "check":
                continue
            for node in ast.walk(method):
                if (
                    isinstance(node, ast.Compare)
                    and node.lineno == line
                    and node.col_offset == column
                    and index < len(node.ops)
                ):
                    node.ops[index] = OPPOSITES[type(node.ops[index])]()
                    matches += 1
    if matches != 1:
        raise ValueError(f"mutation must identify exactly one comparison: {target}")
    return ast.fix_missing_locations(tree)


def child(target: tuple[str, int, int, int] | None) -> int:
    if target is not None:
        import hft_platform.risk.validators as validators

        tree = mutate(SOURCE.read_text(encoding="utf-8"), target)
        exec(compile(tree, str(SOURCE), "exec"), validators.__dict__)
    import pytest

    class Reports:
        calls = 0
        failed_call = False
        invalid = False

        def pytest_collectreport(self, report: pytest.CollectReport) -> None:
            if report.failed or report.skipped:
                self.invalid = True

        def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
            if report.skipped or (report.failed and report.when != "call"):
                self.invalid = True
            if report.when == "call":
                self.calls += 1
                self.failed_call |= report.failed

    reports = Reports()
    result = pytest.main([*TESTS, "-q", "-x", "--no-cov", "-n", "0"], plugins=[reports])

    if reports.invalid or not reports.calls:
        return 2
    if result == 1 and reports.failed_call:
        return 10
    return int(result)


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "--child":
        return child((sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])))
    if len(sys.argv) == 2 and sys.argv[1] == "--baseline":
        return child(None)
    if len(sys.argv) != 1:
        print("usage: unit10_mutation_probe.py", file=sys.stderr)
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
