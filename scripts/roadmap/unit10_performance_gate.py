"""Fail closed if any matched benchmark median regresses by over one percent."""

from __future__ import annotations

import argparse
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_RATIO = Decimal("1.01")


def load_medians(path: Path) -> dict[str, Decimal]:
    data = json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
    entries = data["benchmarks"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("benchmark list is empty or invalid")
    result: dict[str, Decimal] = {}
    for entry in entries:
        name = entry.get("fullname")
        if not isinstance(name, str) or not name or name in result:
            raise ValueError("benchmark name missing or duplicated")
        value = Decimal(str(entry["stats"]["median"]))
        if not value.is_finite() or value <= 0:
            raise ValueError(f"invalid median: {name}")
        result[name] = value
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--current", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        baseline = load_medians(args.baseline)
        current = load_medians(args.current)
        if baseline.keys() != current.keys():
            raise ValueError("benchmark sets differ")
        failures = [name for name in baseline if current[name] > baseline[name] * MAX_RATIO]
    except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as exc:
        print(f"performance gate: invalid evidence: {exc}")
        return 1
    for name in sorted(failures):
        print(f"performance gate: {name}: baseline={baseline[name]}, current={current[name]}")
    print(f"performance gate: compared {len(baseline)}, regressions over 1%: {len(failures)}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
