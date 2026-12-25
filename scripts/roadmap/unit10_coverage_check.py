"""Check total line and branch coverage of a full ``make ci`` report against the roadmap target."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

TARGET_PERCENT = 98


def totals(report: str) -> tuple[int, int, int, int]:
    """Lines covered, lines valid, branches covered, branches valid."""
    root = ET.parse(report).getroot()  # nosec B314 - local coverage.py report
    covered_lines, lines, covered_branches, branches = (
        int(root.attrib[name]) for name in ("lines-covered", "lines-valid", "branches-covered", "branches-valid")
    )
    if lines <= 0 or branches <= 0:
        raise ValueError("the report holds no lines or no branches; run with branch coverage")
    return covered_lines, lines, covered_branches, branches


def main(report: str) -> int:
    covered_lines, lines, covered_branches, branches = totals(report)
    covered, valid = covered_lines + covered_branches, lines + branches
    met = covered * 100 >= valid * TARGET_PERCENT
    print(f"lines {covered_lines}/{lines}, branches {covered_branches}/{branches}")
    print(
        f"combined {covered}/{valid} = {covered / valid:.4%}, target {TARGET_PERCENT}%: {'met' if met else 'NOT met'}"
    )
    return 0 if met else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: unit10_coverage_check.py COVERAGE_XML")
    raise SystemExit(main(sys.argv[1]))
