"""scripts/roadmap/unit01_rule_mutation.py: which expression changes it makes, and which test groups each mutant runs."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def mutation(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts" / "roadmap"))
    return importlib.import_module("unit01_rule_mutation")


def test_comparison_operators_skip_label_matchers_ranges_and_strings(mutation: ModuleType) -> None:
    expr = 'up{job!="a>b"}[5m] > 0.1 and on() gate == bool 0 or x >= 2'
    found = [(expr[start:end], op) for start, end, op in mutation.comparison_operators(expr)]
    assert found == [(">", ">"), ("==", "=="), (">=", ">=")]


def test_alert_mutants_invert_scale_and_change_the_duration(mutation: ModuleType) -> None:
    mutants = mutation.alert_mutants("rate(a[1m]) > 0.1", 120)
    by_description = {item.description: item for item in mutants}

    assert by_description["> to <= (#0)"].expr == "rate(a[1m]) <= 0.1"
    assert by_description["> to >= (#0)"].kind == "boundary"
    assert by_description["threshold 0.1 x2 (#0)"].expr == "rate(a[1m]) > 0.2"
    assert by_description["threshold 0.1 half (#0)"].expr == "rate(a[1m]) > 0.05"
    assert [(item.description, item.for_seconds) for item in mutants if item.kind == "for"] == [
        ("for to 0s", 0),
        ("for 120s to x2", 240),
        ("for 120s to x0.5", 60),
    ]


def test_a_zero_threshold_has_no_scale_mutant_and_a_missing_for_gets_one(mutation: ModuleType) -> None:
    mutants = mutation.alert_mutants("increase(a[5m]) > 0", 0)
    assert [item.kind for item in mutants] == ["invert", "boundary", "for"]
    assert mutants[-1].for_seconds == 600


def test_a_threshold_that_is_not_a_number_is_not_scaled(mutation: ModuleType) -> None:
    kinds = [item.kind for item in mutation.alert_mutants("a > b", 60)]
    assert "scale" not in kinds
    assert "invert" in kinds


def test_a_negative_threshold_is_scaled_with_its_sign(mutation: ModuleType) -> None:
    mutants = {item.description: item.expr for item in mutation.alert_mutants("x == -1", 0)}
    assert mutants["threshold -1 x2 (#0)"] == "x == -2.0"


def test_record_mutants_double_each_literal_outside_selectors(mutation: ModuleType) -> None:
    expr = 'histogram_quantile(0.99, sum(rate(x_bucket{le="5e+08",stage="a1"}[5m])) by (le)) / 1e6 + 0'
    assert [item.description for item in mutation.record_mutants(expr)] == [
        "literal 0.99 x2 (#0)",
        "literal 1e+06 x2 (#1)",
    ]
    assert mutation.record_mutants(expr)[0].expr.startswith("histogram_quantile(1.98,")


def test_parse_seconds_reads_compound_durations(mutation: ModuleType) -> None:
    assert [mutation.parse_seconds(text) for text in ("0s", "5m", "1h30m", "84h", None)] == [0, 300, 5400, 302400, 0]


def _case(alertname: str) -> dict[str, Any]:
    return {"eval_time": "1m", "alertname": alertname, "exp_alerts": []}


def test_reduced_test_docs_keep_only_the_cases_of_the_rule(mutation: ModuleType) -> None:
    doc = {
        "evaluation_interval": "30s",
        "tests": [
            {"input_series": [], "alert_rule_test": [_case("A"), _case("B")], "promql_expr_test": [{"expr": "rec:x"}]},
            {"input_series": [], "alert_rule_test": [_case("B")]},
        ],
    }
    reduced = mutation.reduced_test_docs("A", "alert", [doc])
    assert len(reduced) == 1
    assert reduced[0]["evaluation_interval"] == "30s"
    assert [case["alertname"] for case in reduced[0]["tests"][0]["alert_rule_test"]] == ["A"]
    assert "promql_expr_test" not in reduced[0]["tests"][0]
    assert len(reduced[0]["tests"]) == 1

    recorded = mutation.reduced_test_docs("rec:x", "record", [doc])
    assert [case["expr"] for case in recorded[0]["tests"][0]["promql_expr_test"]] == ["rec:x"]
    assert mutation.reduced_test_docs("C", "alert", [doc]) == []


def test_build_mutants_writes_a_control_and_one_directory_per_mutant(mutation: ModuleType, tmp_path: Path) -> None:
    alerts = tmp_path / "alerts"
    alerts.mkdir()
    rules = {
        "groups": [
            {
                "name": "g",
                "rules": [
                    {"record": "rec:x", "expr": "sum(a) / 2"},
                    {"alert": "A", "expr": "b > 1", "for": "2m"},
                    {"alert": "Untested", "expr": "c > 1"},
                ],
            }
        ]
    }
    (alerts / "rules.yaml").write_text(yaml.safe_dump(rules), encoding="utf-8")
    tests = {
        "rule_files": ["rules.yaml"],
        "tests": [{"input_series": [], "alert_rule_test": [_case("A")], "promql_expr_test": [{"expr": "rec:x"}]}],
    }
    (alerts / "area_test.yaml").write_text(yaml.safe_dump(tests), encoding="utf-8")

    meta = mutation.build_mutants(tmp_path / "work", alerts)

    kinds = sorted((item["rule"], item["kind"]) for item in meta.values())
    assert ("Untested", "notests") in kinds
    assert [pair for pair in kinds if pair[0] == "rec:x"] == [("rec:x", "control"), ("rec:x", "scale")]
    assert sorted(kind for rule, kind in kinds if rule == "A") == [
        "boundary",
        "control",
        "for",
        "for",
        "for",
        "invert",
        "scale",
        "scale",
    ]
    mutated = [key for key, item in meta.items() if item["description"] == "threshold 1 x2 (#0)"]
    written = yaml.safe_load((tmp_path / "work" / "mutants" / mutated[0] / "rules.yaml").read_text(encoding="utf-8"))
    assert [rule.get("record") for rule in written["groups"][0]["rules"]] == ["rec:x"]
    assert written["groups"][1]["rules"][0]["expr"] == "b > 2.0"
    assert (tmp_path / "work" / "mutants" / mutated[0] / "t0.yaml").exists()


def test_report_lines_count_kills_and_name_each_survivor(mutation: ModuleType) -> None:
    meta = {
        "0": {"rule": "A", "kind": "control", "description": "unmutated"},
        "1": {"rule": "A", "kind": "invert", "description": "> to <= (#0)"},
        "2": {"rule": "A", "kind": "scale", "description": "threshold 1 x2 (#0)"},
        "none-B": {"rule": "B", "kind": "notests", "description": "no test names the rule"},
    }
    lines = mutation.report_lines(meta, {"0": "SURVIVED", "1": "KILLED", "2": "SURVIVED"})
    assert lines == [
        "controls_failing=[]",
        "rules_without_tests=['B']",
        "invert: 1/1 killed",
        "scale: 0/1 killed",
        "SURVIVOR A scale: threshold 1 x2 (#0)",
    ]
