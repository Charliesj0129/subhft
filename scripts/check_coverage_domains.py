#!/usr/bin/env python3
"""Domain-weighted coverage gate for HFT platform.

Reads coverage.xml and enforces per-package line-coverage floors. Critical
trading-domain modules (risk/order/execution/gateway/recorder/alpha) carry
floors above the global 70% default so regressions in money-touching code
are visible immediately, not buried under aggregate average.

Aspirational long-term targets (AGENTS.md states the hot-path target as >= 90%):
- risk/order/execution/gateway: 95% line coverage
- recorder: 90%
- alpha governance: 80%

Each floor is the line rate measured on a run,
minus 2 points, rounded down, so a drop of more than 2 points in a package
fails the gate instead of hiding under a floor 12-21 points below the
measurement. Re-measure with `make test-unit-ci && make coverage-domain` and
ratchet up; tests/unit/test_check_coverage_domains.py fails if one is lowered.

Usage:
    python3 scripts/check_coverage_domains.py [--require-all] [coverage.xml]

Exit codes:
    0 - all packages meet their floor
    1 - one or more packages below floor
    2 - coverage.xml missing or unparseable
"""

from __future__ import annotations

import argparse
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from defusedxml import ElementTree as SafeET

# Per-package line-rate floors (percent): measured minus 2 points, rounded
# down (measured 2026-10-15, main tree; the
# measured rate is in each comment). Bump these up as coverage improves; do
# not lower them without an architecture review.
PACKAGE_FLOORS: dict[str, float] = {
    # Critical risk/execution domains - aspirational 95%
    "risk": 92.0,  # measured 94.14
    "order": 90.0,  # measured 92.48
    "execution": 92.0,  # measured 94.23
    "gateway": 94.0,  # measured 96.11
    # Recorder - aspirational 90%
    "recorder": 87.0,  # measured 89.53
    # Alpha governance - target 80%
    "alpha": 90.0,  # measured 92.99
    # Ratchet anchors for the entry-point glue (".") and the low-level IPC
    # primitives, and for strategies.alpha below. Their explicit floors
    # prevent regression while we incrementally add unit coverage. Bump as
    # coverage grows.
    ".": 88.0,  # measured 90.80
    "ipc": 81.0,  # measured 83.82
    # strategies.alpha is live alpha strategy bindings exercised primarily
    # via integration / promotion gates rather than unit tests. Pinned
    # ratchet anchor (measured 22.78, already within 2 points); raise once
    # unit coverage lands.
    "strategies.alpha": 22.0,
}

# Floor applied to packages not listed in PACKAGE_FLOORS.
DEFAULT_FLOOR: float = 70.0


CRITICAL_FILES = frozenset(
    {
        "core/settlement.py",
        "core/write_all.py",
        "risk/admission_journal.py",
        "risk/halt_causes.py",
        "risk/kill_switch.py",
        "risk/manual_latches.py",
        "risk/latch_record.py",
        "ops/release_audit.py",
        "gateway/dedup_snapshot.py",
        "gateway/dedup.py",
        "gateway/exposure.py",
        "execution/normalizer.py",
        "execution/auto_recovery.py",
        "execution/fill_validation.py",
        "execution/proven_repair.py",
        "observability/metric_write.py",
    }
)


def _critical_coverage_complete(root: ET.Element) -> bool:
    """Check individual lines and branches even when the package average passes."""
    missing = set(CRITICAL_FILES)
    for module in root.iter("class"):
        path = module.get("filename", "").removeprefix("src/").removeprefix("hft_platform/")
        if path not in CRITICAL_FILES:
            continue
        if path not in missing:
            sys.stderr.write(f"Duplicate critical file {path}\n")
            return False
        missing.remove(path)
        has_branch = False
        for line in module.findall("./lines/line"):
            if not re.fullmatch(r"[1-9][0-9]*", line.get("hits", "")):
                sys.stderr.write(f"Uncovered line in {path} at {line.get('number')}\n")
                return False
            if line.get("branch") == "true":
                has_branch = True
                if line.get("missing-branches") or not re.fullmatch(
                    r"100% \(([1-9][0-9]*)/\1\)", line.get("condition-coverage", "")
                ):
                    sys.stderr.write(f"Incomplete branch coverage in {path} at {line.get('number')}\n")
                    return False
        if not has_branch:
            sys.stderr.write(f"Missing branch instrumentation in {path}\n")
            return False
    if missing:
        sys.stderr.write(f"Missing critical files {sorted(missing)}\n")
        return False
    return True


def _domain(name: str) -> str:
    for prefix in ("src.hft_platform", "hft_platform"):
        if name == prefix:
            return "."
        if name.startswith(prefix + "."):
            return name[len(prefix) + 1 :]
    return name


def main(coverage_path: Path, *, require_all: bool = False) -> int:
    if not coverage_path.is_file():
        sys.stderr.write(f"ERROR: coverage report not found at {coverage_path}" + "\n")
        sys.stderr.write("Hint: run `make test-unit-ci` first to generate coverage.xml." + "\n")
        return 2

    try:
        root = SafeET.parse(coverage_path).getroot()
    except ET.ParseError as exc:
        sys.stderr.write(f"ERROR: failed to parse {coverage_path}: {exc}" + "\n")
        return 2

    rows: list[tuple[str, float, float]] = []
    failures: list[tuple[str, float, float]] = []

    seen: set[str] = set()
    for package in root.iter("package"):
        name = _domain(package.get("name", "").strip())
        if not name or name in seen:
            sys.stderr.write(f"Missing or duplicate coverage domain {name!r}\n")
            return 1
        seen.add(name)
        try:
            rate = float(package.get("line-rate", "")) * 100.0
        except ValueError:
            rate = -1.0
        if not 0 <= rate <= 100:
            sys.stderr.write(f"Invalid line rate for {name}\n")
            return 1
        floor = PACKAGE_FLOORS.get(name, DEFAULT_FLOOR)
        rows.append((name, rate, floor))
        if rate + 1e-9 < floor:
            failures.append((name, rate, floor))

    if not seen:
        sys.stderr.write("Empty coverage report\n")
        return 1
    missing = PACKAGE_FLOORS.keys() - seen
    if require_all and missing:
        sys.stderr.write(f"Missing coverage domains {sorted(missing)}\n")
        return 1

    if require_all and not _critical_coverage_complete(root):
        return 1
    rows.sort()
    sys.stdout.write("Domain-weighted coverage gate" + "\n")
    sys.stdout.write("=" * 60 + "\n")
    sys.stdout.write(f"{'Package':<25}{'Coverage':>12}{'Floor':>10}{'Status':>10}" + "\n")
    sys.stdout.write("-" * 60 + "\n")
    for name, rate, floor in rows:
        status = "OK" if rate + 1e-9 >= floor else "FAIL"
        sys.stdout.write(f"{name:<25}{rate:>11.2f}%{floor:>9.1f}%{status:>10}" + "\n")
    sys.stdout.write("-" * 60 + "\n")

    if failures:
        sys.stdout.write("\n")
        sys.stderr.write(f"FAILED: {len(failures)} package(s) below floor:" + "\n")
        for name, rate, floor in failures:
            sys.stderr.write(f"  {name}: {rate:.2f}% < {floor:.1f}%" + "\n")
        return 1

    sys.stdout.write(f"PASSED: all {len(rows)} package(s) meet domain floors" + "\n")
    return 0


if __name__ == "__main__":
    _parser = argparse.ArgumentParser(description="Per-domain coverage floors. Exit 0 pass, 1 findings, 2 usage.")
    _parser.add_argument("coverage_xml", nargs="?", type=Path, default=Path("coverage.xml"))
    _parser.add_argument(
        "--require-all",
        action="store_true",
        help="Require all ratcheted domains and complete coverage of critical persistence helpers",
    )
    _args = _parser.parse_args()
    sys.exit(main(_args.coverage_xml, require_all=_args.require_all))
