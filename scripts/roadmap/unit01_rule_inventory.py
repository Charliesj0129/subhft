#!/usr/bin/env python3
"""Measure how much of every Prometheus rule a promtool unit test exercises.

An alert is covered only when one case expects it to fire and another expects it to stay quiet on series its expression
reads (a near miss: below the threshold, or inside the for: duration). A recording rule is covered only when a
promql_expr_test evaluates it to at least one sample. A case that merely names a rule is not coverage.

Exit 0 when every rule is covered, 1 otherwise. Run it directly, or through tests/unit/test_alert_rule_test_coverage.py.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALERTS_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
IDENTIFIER = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
KNOWN_UNFIREABLE: dict[str, str] = {}


@dataclass(frozen=True)
class Rule:
    path: Path
    name: str
    kind: str
    expr: str


@dataclass
class TestGroup:
    """One entry of the tests: list of a promtool unit-test file."""

    source: Path
    label: str
    rule_paths: frozenset[Path]
    input_metrics: frozenset[str]
    alert_cases: list[tuple[str, bool]] = field(default_factory=list)
    expr_tests: list[tuple[str, bool]] = field(default_factory=list)


@dataclass
class Coverage:
    rule: Rule
    fires: bool = False
    quiet_near_miss: bool = False
    expression_tested: bool = False

    @property
    def covered(self) -> bool:
        if self.rule.kind == "alert":
            return self.fires and self.quiet_near_miss
        return self.expression_tested

    def missing(self) -> str:
        if self.rule.kind == "record":
            return "no promql_expr_test evaluates it to a sample"
        gaps = []
        if not self.fires:
            gaps.append("no case expects it to fire")
        if not self.quiet_near_miss:
            gaps.append("no quiet case on series its expression reads")
        return " and ".join(gaps)


def test_file_paths(alerts_dir: Path) -> list[Path]:
    return sorted(alerts_dir.rglob("*_test.yaml"))


def rule_file_paths(alerts_dir: Path) -> list[Path]:
    paths = []
    for path in sorted([*alerts_dir.rglob("*.yaml"), *alerts_dir.rglob("*.yml")]):
        if path.name.endswith("_test.yaml") or path.name.startswith("alertmanager"):
            continue
        paths.append(path)
    return paths


def load_rules(alerts_dir: Path) -> list[Rule]:
    rules: list[Rule] = []
    for path in rule_file_paths(alerts_dir):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("groups") or []:
            for rule in group.get("rules") or []:
                kind = "alert" if "alert" in rule else "record"
                rules.append(Rule(path.resolve(), str(rule[kind]), kind, str(rule.get("expr", ""))))
    return rules


def metric_name(series: str) -> str:
    match = IDENTIFIER.match(series.strip())
    return match.group(0) if match else ""


def load_groups(alerts_dir: Path) -> list[TestGroup]:
    groups: list[TestGroup] = []
    for path in test_file_paths(alerts_dir):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        rule_paths = frozenset((path.parent / entry).resolve() for entry in doc.get("rule_files") or [])
        for index, test in enumerate(doc.get("tests") or []):
            input_metrics = frozenset(metric_name(series["series"]) for series in test.get("input_series") or [])
            group = TestGroup(path, f"{path.name}#{index} {test.get('name', '')}".strip(), rule_paths, input_metrics)
            for case in test.get("alert_rule_test") or []:
                group.alert_cases.append((case["alertname"], bool(case.get("exp_alerts"))))
            for case in test.get("promql_expr_test") or []:
                group.expr_tests.append((str(case["expr"]), bool(case.get("exp_samples"))))
            groups.append(group)
    return groups


def expression_identifiers(expr: str, recorded: dict[str, str], seen: frozenset[str] = frozenset()) -> set[str]:
    """Every identifier of expr, following a recorded series to the expression that produces it."""
    names = set(IDENTIFIER.findall(expr))
    for name in sorted(names & recorded.keys() - seen):
        names |= expression_identifiers(recorded[name], recorded, seen | {name})
    return names


def assess(rules: list[Rule], groups: list[TestGroup]) -> list[Coverage]:
    recorded = {rule.name: rule.expr for rule in rules if rule.kind == "record"}
    results = []
    for rule in rules:
        result = Coverage(rule)
        reads = expression_identifiers(rule.expr, recorded)
        for group in groups:
            if rule.path not in group.rule_paths:
                continue
            for alertname, fires in group.alert_cases:
                if rule.kind != "alert" or alertname != rule.name:
                    continue
                if fires:
                    result.fires = True
                elif group.input_metrics & reads:
                    result.quiet_near_miss = True
            for expr, has_samples in group.expr_tests:
                if rule.kind == "record" and has_samples and rule.name in IDENTIFIER.findall(expr):
                    result.expression_tested = True
        results.append(result)
    return results


def coverage_problems(results: list[Coverage], unfireable: dict[str, str] | None = None) -> list[str]:
    unfireable = KNOWN_UNFIREABLE if unfireable is None else unfireable
    by_name = {item.rule.name: item for item in results if item.rule.kind == "alert"}
    problems = []
    for item in results:
        if item.covered or item.rule.name in unfireable:
            continue
        problems.append(f"{item.rule.kind} {item.rule.name} ({item.rule.path.name}): {item.missing()}")
    for name in sorted(unfireable):
        item = by_name.get(name)
        if item is None:
            problems.append(f"{name} is listed as unfireable but no alert has that name")
        elif item.fires:
            problems.append(f"{name} now has a case that fires: remove it from KNOWN_UNFIREABLE")
        elif not item.quiet_near_miss:
            problems.append(f"{name} is listed as unfireable but has no quiet case showing why")
    return problems


def duplicate_rule_names(rules: list[Rule]) -> list[str]:
    seen: dict[str, Path] = {}
    duplicates = []
    for rule in rules:
        if rule.name in seen:
            duplicates.append(f"{rule.name} is defined in {seen[rule.name].name} and {rule.path.name}")
        seen.setdefault(rule.name, rule.path)
    return duplicates


def unloaded_rule_files(rules: list[Rule], groups: list[TestGroup]) -> list[str]:
    loaded = set().union(*(group.rule_paths for group in groups)) if groups else set()
    return sorted({rule.path.name for rule in rules if rule.path not in loaded})


def summary_lines(results: list[Coverage]) -> Iterator[str]:
    alerts = [item for item in results if item.rule.kind == "alert"]
    records = [item for item in results if item.rule.kind == "record"]
    yield f"configured_rules={len(results)} alerts={len(alerts)} recording={len(records)}"
    yield (
        f"alerts_fire_and_quiet={sum(item.covered for item in alerts)}/{len(alerts)} "
        f"alerts_fire={sum(item.fires for item in alerts)} alerts_quiet={sum(item.quiet_near_miss for item in alerts)}"
    )
    yield f"recording_rules_expression_tested={sum(item.covered for item in records)}/{len(records)}"
    yield "known_unfireable=" + ",".join(sorted(KNOWN_UNFIREABLE))


def main() -> int:
    rules = load_rules(ALERTS_DIR)
    groups = load_groups(ALERTS_DIR)
    results = assess(rules, groups)
    problems = coverage_problems(results) + duplicate_rule_names(rules)
    sys.stdout.write("\n".join(summary_lines(results)) + "\n")
    sys.stdout.write("".join(f"UNCOVERED {problem}\n" for problem in problems))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
