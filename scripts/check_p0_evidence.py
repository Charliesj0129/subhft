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


def measurement_command(command: str) -> bool:
    """Recognize the inventory's direct benchmark and pytest invocations as inert text."""
    if not re.fullmatch(r"[a-zA-Z0-9_./= :+-]+", command):
        return False
    args = command.split()
    while args and re.fullmatch(r"UV_(?:CACHE_DIR|OFFLINE|NO_SYNC)=.+", args[0]):
        args.pop(0)
    # A single CPU selection changes placement only. Validate the entire
    # underlying measurement as usual, without executing either command.
    if len(args) > 3 and args[:2] == ["taskset", "-c"] and args[2].isdigit():
        args = args[3:]
    if args[:2] == ["uv", "run"]:
        args = args[2:]
        if args[:1] == ["--no-sync"]:
            args = args[1:]
    if not args or any(arg in {"--help", "-h", "--version", "--collect-only", "--co"} for arg in args):
        return False
    if args[0] in {"python", "python3", ".venv/bin/python"}:
        args = args[1:]
        if args[:1] == ["-u"]:
            args = args[1:]
        if args[:2] != ["-m", "pytest"]:
            return bool(args and re.fullmatch(r"scripts/roadmap/[a-zA-Z0-9_]+[.]py", args[0]))
        args = args[1:]
    if args[:1] != ["pytest"]:
        return False
    seen_test = False
    args = args[1:]
    while args:
        arg = args.pop(0)
        if arg in {"-q", "-v", "--no-cov"}:
            continue
        if arg == "-n" and args and (args[0].isdigit() or args[0] == "auto"):
            args.pop(0)
            continue
        if not re.fullmatch(r"tests/(?:[a-zA-Z0-9_-]+/)*test_[a-zA-Z0-9_]+[.]py(?:::[a-zA-Z0-9_]+)*", arg):
            return False
        seen_test = True
    return seen_test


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
            not commands
            or not all(measurement_command(cmd) for cmd in commands)
            or measured.casefold() in {"—", "-", "unmeasured", "not measured", "n/a", "未量測"}
            or notes == "—"
        ):
            raise ValueError(f"{name}: MET requires a command, observation and evidence")
        for path in references:
            candidate = ROOT / path
            if ".." in Path(path).parts or not candidate.is_file() or not candidate.resolve().is_relative_to(ROOT):
                raise ValueError(f"{name}: missing command input {path}")
        results.append((local, production))
    if len(results) != len(expected):
        raise ValueError(f"expected {len(expected)} metrics, got {len(results)}")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-complete", action="store_true", help="reject any outstanding local or production row"
    )
    args = parser.parse_args()
    incomplete = False
    local: Counter[str] = Counter()
    production: Counter[str] = Counter()
    try:
        for unit, expected in targets((ROADMAP / "metrics-spec-t3.md").read_text()).items():
            path = ROADMAP / f"p0/unit-{unit}.md"
            try:
                rows = check_unit(path.read_text(), expected)
            except ValueError as exc:
                raise ValueError(f"{path.name}: {exc}") from exc
            for (metric, _), (kernel, service) in zip(expected, rows, strict=True):
                if args.require_complete and (kernel != "MET" or service != "MET"):
                    incomplete = True
                    sys.stderr.write(f"U{unit} {metric} local={kernel} production={service}\n")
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
    return int(incomplete)


if __name__ == "__main__":
    raise SystemExit(main())
