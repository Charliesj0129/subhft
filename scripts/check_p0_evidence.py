"""Verify the P0 evidence inventory against the owner's T3 specification without executing document text."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROADMAP = ROOT / "docs/roadmap"
P0_SHA256 = "bd910012c77578c860d665d5239e93738cb75c7ffd19e597811e661ce1f1d493"
STATUSES = {"MET", "NOT_MET", "NEEDS_BROKER", "NEEDS_PROD", "NEEDS_GITHUB"}
HEADER = (
    "| Metric | Target | Kernel/local check (exact command) | Kernel/local measured |"
    " Kernel status | Production status | Evidence / notes |"
)
REFERENCE = re.compile(r"(?<![\w/])(?:tests|src|scripts|config)/[\w./-]+\.(?:py|ya?ml)\b")


def targets(spec: str) -> dict[str, list[tuple[str, str]]]:
    body = spec.partition("P0 — ")[2].partition("P1 — ")[0]
    if hashlib.sha256(body.encode()).hexdigest() != P0_SHA256:
        raise ValueError("P0 specification changed. Review the original targets before updating the fingerprint.")
    units: dict[str, list[tuple[str, str]]] = {}
    for line in body.splitlines()[1:]:
        if line[2:4] == ". ":
            rows = units[line[:2]] = []
        elif line and not line.startswith("量化指標"):
            name, target = re.split(" {2,}", line)
            rows.append((name, target))
    return units


def check_unit(text: str, expected: list[tuple[str, str]]) -> list[tuple[str, str]]:
    lines = text.splitlines()
    if lines.count(HEADER) != 1:
        raise ValueError("expected one P0 evidence table")
    start = lines.index(HEADER) + 1
    if start >= len(lines) or not re.fullmatch(r"\|(?: *:?-{3,}:? *\|){7}", lines[start]):
        raise ValueError("malformed evidence header")
    results = []
    for number, line in enumerate(lines[start + 1 :]):
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) != 7 or not all(cells) or not line.endswith("|"):
            raise ValueError(f"malformed evidence row {number + 1}")
        name, target, command, measured, local, production, notes = cells
        if number >= len(expected) or (name, target) != expected[number]:
            raise ValueError(f"unexpected metric or target at row {number + 1}: {name} {target}")
        if {local, production} - STATUSES:
            raise ValueError(f"{name}: unknown status")
        references = REFERENCE.findall(command)
        commands = re.findall(r"`([^`]+)`", command)
        if "MET" in (local, production) and (
            not any(REFERENCE.search(cmd) for cmd in commands)
            or measured.casefold() in {"—", "-", "unmeasured", "not measured", "n/a", "未量測"}
            or notes == "—"
        ):
            raise ValueError(f"{name}: MET requires a command, observation and evidence")
        for path in references:
            if ".." in Path(path).parts or not (ROOT / path).is_file():
                raise ValueError(f"{name}: missing command input {path}")
        results.append((local, production))
    if len(results) != len(expected):
        raise ValueError(f"expected {len(expected)} metrics, got {len(results)}")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    local: Counter[str] = Counter()
    production: Counter[str] = Counter()
    try:
        for unit, expected in targets((ROADMAP / "metrics-spec-t3.md").read_text()).items():
            path = ROADMAP / f"p0/unit-{unit}.md"
            try:
                rows = check_unit(path.read_text(), expected)
            except ValueError as exc:
                raise ValueError(f"{path.name}: {exc}") from exc
            for kernel, service in rows:
                local[kernel] += 1
                production[service] += 1
            sys.stdout.write(
                f"unit {unit}: {len(rows)} targets, local MET {sum(k == 'MET' for k, _ in rows)}, "
                f"production MET {sum(s == 'MET' for _, s in rows)}\n"
            )
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"P0 evidence check failed: {exc}\n")
        return 1
    sys.stdout.write(
        f"P0 inventory: {local.total()} targets. Recorded statuses only, no measurements rerun.\n"
        f"Local {dict(local)}\nProduction {dict(production)}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
