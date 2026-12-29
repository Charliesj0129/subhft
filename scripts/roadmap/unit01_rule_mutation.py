#!/usr/bin/env python3
"""Mutate each Prometheus rule in a temporary copy and run its promtool tests against every mutant.

A mutant that still passes shows a test that would not notice the change. Alerts get four kinds: invert (a comparison
flipped), scale (the threshold doubled or halved), for (the duration set to 0s, doubled or halved; an alert without one
gets 10m) and boundary (> to >=). Recording rules get one numeric literal doubled at a time. Each mutant is a rules file
holding the recording rules plus the one mutated rule, with only the test groups that name that rule, so a promtool run
costs about a second. An unmutated control runs first for every rule and must pass.

    python scripts/roadmap/unit01_rule_mutation.py run --workdir /tmp/mutants --workers 2
    python scripts/roadmap/unit01_rule_mutation.py report --workdir /tmp/mutants

Needs Docker and the prom/prometheus image the Makefile pins. Nothing under the repository is written. Survivors of the
for kind can be equivalent when the evaluation interval is longer than the changed duration; survivors of the scale kind
can be equivalent for a gauge that only takes the values 0 and 1.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALERTS_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
PROMTOOL_IMAGE = "prom/prometheus:v3.17.0"
NUMBER = re.compile(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
THRESHOLD_PREFIX = re.compile(r"\s*(?:bool\s+)?\(?\s*(-?)")
DURATION = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
INVERSE = {">": "<=", "<": ">=", ">=": "<", "<=": ">", "==": "!=", "!=": "=="}
BOUNDARY = {">": ">=", "<": "<=", ">=": ">", "<=": "<"}
NO_NUMBER_BEFORE = frozenset("_:") | frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


@dataclass(frozen=True)
class Mutant:
    kind: str
    description: str
    expr: str
    for_seconds: int | None = None


def selector_free_indices(expr: str) -> Iterator[int]:
    """Indices of expr outside quoted strings, label matchers in braces and ranges in brackets."""
    quote = ""
    depth = 0
    skip = False
    for index, char in enumerate(expr):
        if skip:
            skip = False
        elif quote:
            skip = char == "\\"
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
        elif depth == 0:
            yield index


def comparison_operators(expr: str) -> list[tuple[int, int, str]]:
    found: list[tuple[int, int, str]] = []
    resume = 0
    for index in selector_free_indices(expr):
        if index < resume:
            continue
        pair = expr[index : index + 2]
        if pair in ("<=", ">=", "==", "!="):
            found.append((index, index + 2, pair))
            resume = index + 2
        elif expr[index] in "<>":
            found.append((index, index + 1, expr[index]))
    return found


def threshold_after(expr: str, end: int) -> tuple[int, int, float] | None:
    prefix = THRESHOLD_PREFIX.match(expr, end)
    number = NUMBER.match(expr, prefix.end()) if prefix else None
    if prefix is None or number is None:
        return None
    start = prefix.start(1) if prefix.group(1) else number.start()
    return start, number.end(), float(prefix.group(1) + number.group(0))


def numeric_literals(expr: str) -> list[tuple[int, int, float]]:
    found: list[tuple[int, int, float]] = []
    resume = 0
    for index in selector_free_indices(expr):
        starts_number = expr[index].isdecimal() or expr[index] == "."
        previous_is_name = index > 0 and expr[index - 1] in NO_NUMBER_BEFORE
        if index < resume or not starts_number or previous_is_name:
            continue
        match = NUMBER.match(expr, index)
        if match:
            found.append((match.start(), match.end(), float(match.group(0))))
            resume = match.end()
    return found


def parse_seconds(text: str | None) -> int:
    match = DURATION.fullmatch(str(text or ""))
    hours, minutes, seconds = (int(part or 0) for part in match.groups()) if match else (0, 0, 0)
    return hours * 3600 + minutes * 60 + seconds


def comparison_mutants(expr: str) -> list[Mutant]:
    mutants: list[Mutant] = []
    for position, (start, end, operator) in enumerate(comparison_operators(expr)):
        mutants.append(
            Mutant(
                "invert",
                f"{operator} to {INVERSE[operator]} (#{position})",
                expr[:start] + INVERSE[operator] + expr[end:],
            )
        )
        if operator in BOUNDARY:
            mutants.append(
                Mutant(
                    "boundary",
                    f"{operator} to {BOUNDARY[operator]} (#{position})",
                    expr[:start] + BOUNDARY[operator] + expr[end:],
                )
            )
        threshold = threshold_after(expr, end)
        if threshold and threshold[2] != 0:
            for tag, factor in (("x2", 2.0), ("half", 0.5)):
                scaled = expr[: threshold[0]] + repr(threshold[2] * factor) + expr[threshold[1] :]
                mutants.append(Mutant("scale", f"threshold {threshold[2]:g} {tag} (#{position})", scaled))
    return mutants


def duration_mutants(expr: str, for_seconds: int) -> list[Mutant]:
    if for_seconds == 0:
        return [Mutant("for", "for 0s to 600s", expr, 600)]
    mutants = [Mutant("for", "for to 0s", expr, 0), Mutant("for", f"for {for_seconds}s to x2", expr, for_seconds * 2)]
    if for_seconds >= 120:
        mutants.append(Mutant("for", f"for {for_seconds}s to x0.5", expr, for_seconds // 2))
    return mutants


def alert_mutants(expr: str, for_seconds: int) -> list[Mutant]:
    return comparison_mutants(expr) + duration_mutants(expr, for_seconds)


def record_mutants(expr: str) -> list[Mutant]:
    return [
        Mutant("scale", f"literal {value:g} x2 (#{position})", expr[:start] + repr(value * 2) + expr[end:])
        for position, (start, end, value) in enumerate(numeric_literals(expr))
        if value != 0
    ]


def load_rules(alerts_dir: Path) -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    for path in sorted([*alerts_dir.glob("*.yaml"), *alerts_dir.glob("*.yml")]):
        if path.name.endswith("_test.yaml") or path.name.startswith("alertmanager"):
            continue
        for group in yaml.safe_load(path.read_text(encoding="utf-8")).get("groups") or []:
            for rule in group.get("rules") or []:
                rules[rule.get("alert") or rule["record"]] = rule
    return rules


def reduced_test_docs(name: str, kind: str, test_docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each test file cut down to the groups, and in them the cases, that name the rule."""
    reduced = []
    for doc in test_docs:
        groups = []
        for group in doc["tests"]:
            kept = copy.deepcopy(group)
            if kind == "alert":
                kept["alert_rule_test"] = [
                    case for case in group.get("alert_rule_test") or [] if case["alertname"] == name
                ]
                kept.pop("promql_expr_test", None)
                wanted = kept["alert_rule_test"]
            else:
                kept.pop("alert_rule_test", None)
                kept["promql_expr_test"] = [
                    case for case in group.get("promql_expr_test") or [] if case["expr"].split("{")[0] == name
                ]
                wanted = kept["promql_expr_test"]
            if wanted:
                groups.append(kept)
        if groups:
            reduced.append(
                {
                    "rule_files": ["rules.yaml"],
                    "evaluation_interval": doc.get("evaluation_interval", "1m"),
                    "tests": groups,
                }
            )
    return reduced


def write_mutant(
    directory: Path, recording: list[dict[str, Any]], rule: dict[str, Any], docs: list[dict[str, Any]]
) -> None:
    directory.mkdir()
    groups = [{"name": "recording", "rules": copy.deepcopy(recording)}, {"name": "mutated", "rules": [rule]}]
    (directory / "rules.yaml").write_text(yaml.safe_dump({"groups": groups}, width=1000), encoding="utf-8")
    for index, doc in enumerate(docs):
        (directory / f"t{index}.yaml").write_text(yaml.safe_dump(doc, width=1000), encoding="utf-8")


def build_mutants(
    workdir: Path, alerts_dir: Path = ALERTS_DIR, only: set[str] | None = None
) -> dict[str, dict[str, str]]:
    root = workdir / "mutants"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    rules = load_rules(alerts_dir)
    test_docs = [yaml.safe_load(path.read_text(encoding="utf-8")) for path in sorted(alerts_dir.glob("*_test.yaml"))]
    meta: dict[str, dict[str, str]] = {}
    for name, rule in rules.items():
        if only and name not in only:
            continue
        kind = "alert" if "alert" in rule else "record"
        docs = reduced_test_docs(name, kind, test_docs)
        if not docs:
            meta[f"none-{name}"] = {"rule": name, "kind": "notests", "description": "no test names the rule"}
            continue
        recording = [other for other in rules.values() if "record" in other and other is not rule]
        expr = str(rule["expr"])
        mutants = alert_mutants(expr, parse_seconds(rule.get("for"))) if kind == "alert" else record_mutants(expr)
        for mutant in [Mutant("control", "unmutated", expr, None), *mutants]:
            changed = copy.deepcopy(rule)
            changed["expr"] = mutant.expr
            if mutant.for_seconds is not None:
                changed["for"] = f"{mutant.for_seconds}s"
            identifier = f"{len(meta):05d}"
            write_mutant(root / identifier, recording, changed, docs)
            meta[identifier] = {"rule": name, "kind": mutant.kind, "description": mutant.description}
    (workdir / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def run_mutants(workdir: Path, workers: int) -> dict[str, str]:
    root = workdir / "mutants"
    logs = workdir / "logs"
    shutil.rmtree(logs, ignore_errors=True)
    logs.mkdir()
    logs.chmod(0o777)
    ids = sorted(path.name for path in root.iterdir())
    script = (
        "while read id; do if promtool test rules /m/$id/t*.yaml >/o/$id.log 2>&1; "
        'then echo "$id SURVIVED"; else echo "$id KILLED"; fi; done < /l/ids.txt'
    )
    processes = []
    for worker in range(workers):
        listing = workdir / f"ids{worker}"
        listing.mkdir(exist_ok=True)
        (listing / "ids.txt").write_text("\n".join(ids[worker::workers]) + "\n", encoding="utf-8")
        command = [
            "docker",
            "run",
            "--rm",
            "--cpus",
            "1",
            "--entrypoint",
            "sh",
            "-v",
            f"{root}:/m:ro",
            "-v",
            f"{logs}:/o",
            "-v",
            f"{listing}:/l:ro",
            PROMTOOL_IMAGE,
            "-c",
            script,
        ]
        processes.append(subprocess.Popen(command, stdout=subprocess.PIPE, text=True))
    results = dict(line.split() for process in processes for line in process.communicate()[0].splitlines())
    (workdir / "results.json").write_text(json.dumps(results), encoding="utf-8")
    return results


def report_lines(meta: dict[str, dict[str, str]], results: dict[str, str]) -> list[str]:
    controls = [
        item["rule"] for key, item in meta.items() if item["kind"] == "control" and results.get(key) != "SURVIVED"
    ]
    totals: dict[str, list[int]] = {}
    survivors = []
    for key, item in meta.items():
        if item["kind"] in ("control", "notests"):
            continue
        counts = totals.setdefault(item["kind"], [0, 0])
        counts[0] += 1
        if results.get(key) == "KILLED":
            counts[1] += 1
        else:
            survivors.append(f"SURVIVOR {item['rule']} {item['kind']}: {item['description']}")
    lines = [
        f"controls_failing={controls}",
        f"rules_without_tests={[v['rule'] for v in meta.values() if v['kind'] == 'notests']}",
    ]
    lines += [f"{kind}: {killed}/{total} killed" for kind, (total, killed) in sorted(totals.items())]
    return lines + sorted(survivors)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("build", "run", "report"))
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args(argv)
    args.workdir.mkdir(parents=True, exist_ok=True)
    if args.command == "build":
        sys.stdout.write(f"{len(build_mutants(args.workdir, only=set(args.only) or None))} entries\n")
    elif args.command == "run":
        build_mutants(args.workdir, only=set(args.only) or None)
        sys.stdout.write(f"{len(run_mutants(args.workdir, args.workers))} results\n")
    else:
        meta = json.loads((args.workdir / "meta.json").read_text(encoding="utf-8"))
        results = json.loads((args.workdir / "results.json").read_text(encoding="utf-8"))
        sys.stdout.write("\n".join(report_lines(meta, results)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
