"""Every Prometheus rule must have a promtool unit test that exercises it, and a new rule must arrive with one.

An alert counts as covered only when one case in a config/monitoring/alerts/*_test.yaml expects it to fire and another
expects it to stay quiet on series its expression reads (a near miss: below the threshold, inside the for: duration, or
behind a closed gate). A recording rule counts only when a promql_expr_test evaluates it to at least one sample. A case that
merely names a rule is not coverage: ExecFillDataLossDetected read a series nothing exported for weeks while a test
file named it.

The measurement lives in scripts/roadmap/unit01_rule_inventory.py, which the roadmap evidence runs directly. The only
exemption is KNOWN_UNFIREABLE there: an alert that no input can make fire, with the reason. It must keep a quiet case that
shows why, and it leaves the list the moment a case makes it fire. ``make alert-rules-test`` runs the cases themselves;
this file needs no promtool.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALERTS_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
MAKEFILE_TEST_FILES = "ALERT_TEST_FILES := $(sort $(wildcard config/monitoring/alerts/*_test.yaml))"


@pytest.fixture
def inventory(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts" / "roadmap"))
    return importlib.import_module("unit01_rule_inventory")


def _write(path: Path, doc: dict[str, Any]) -> None:
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")


def _alert(name: str, expr: str, severity: str = "warning") -> dict[str, Any]:
    return {"alert": name, "expr": expr, "labels": {"severity": severity}}


def _case(alertname: str, fires: bool) -> dict[str, Any]:
    return {"eval_time": "1m", "alertname": alertname, "exp_alerts": [{"exp_labels": {}}] if fires else []}


def _group(series: list[str], cases: list[dict[str, Any]], exprs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "interval": "1m",
        "input_series": [{"series": name, "values": "1+0x5"} for name in series],
        "alert_rule_test": cases,
        "promql_expr_test": exprs or [],
    }


def _problems(inventory: ModuleType, directory: Path, unfireable: dict[str, str] | None = None) -> list[str]:
    results = inventory.assess(inventory.load_rules(directory), inventory.load_groups(directory))
    return inventory.coverage_problems(results, unfireable or {})


def test_every_configured_rule_has_a_promtool_test_that_exercises_it(inventory: ModuleType) -> None:
    rules = inventory.load_rules(ALERTS_DIR)
    results = inventory.assess(rules, inventory.load_groups(ALERTS_DIR))

    assert len(rules) > 130
    assert inventory.coverage_problems(results) == []
    assert inventory.duplicate_rule_names(rules) == []


def test_every_rule_file_is_loaded_by_some_promtool_test_file(inventory: ModuleType) -> None:
    rules = inventory.load_rules(ALERTS_DIR)
    assert inventory.unloaded_rule_files(rules, inventory.load_groups(ALERTS_DIR)) == []


def test_no_critical_alert_is_exempt_from_a_firing_test(inventory: ModuleType) -> None:
    severity = {
        alert: rule.get("labels", {}).get("severity")
        for path in inventory.rule_file_paths(ALERTS_DIR)
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
        for rule in group["rules"]
        for alert in [rule.get("alert")]
        if alert
    }
    assert [name for name in inventory.KNOWN_UNFIREABLE if severity.get(name) == "critical"] == []


def test_the_makefile_runs_every_promtool_test_file_the_inventory_counts(inventory: ModuleType) -> None:
    assert MAKEFILE_TEST_FILES in MAKEFILE_PATH.read_text(encoding="utf-8")
    counted = inventory.test_file_paths(ALERTS_DIR)
    assert counted
    assert [path for path in counted if path.parent != ALERTS_DIR] == []
    assert sorted(ALERTS_DIR.rglob("*_test.y*ml")) == counted


def test_an_alert_needs_a_firing_case_and_a_quiet_case_on_series_it_reads(
    inventory: ModuleType, tmp_path: Path
) -> None:
    _write(
        tmp_path / "rules.yaml",
        {
            "groups": [
                {
                    "name": "g",
                    "rules": [
                        _alert("Both", "metric_a > 1"),
                        _alert("FireOnly", "metric_b > 1"),
                        _alert("QuietOnUnrelatedSeries", "metric_c > 1"),
                        _alert("Untouched", "metric_d > 1"),
                    ],
                }
            ]
        },
    )
    _write(
        tmp_path / "area_test.yaml",
        {
            "rule_files": ["rules.yaml"],
            "tests": [
                _group(["metric_a"], [_case("Both", True), _case("Both", False)]),
                _group(["metric_b"], [_case("FireOnly", True)]),
                _group(
                    ["unrelated_metric"],
                    [_case("QuietOnUnrelatedSeries", True), _case("QuietOnUnrelatedSeries", False)],
                ),
            ],
        },
    )

    assert _problems(inventory, tmp_path) == [
        "alert FireOnly (rules.yaml): no quiet case on series its expression reads",
        "alert QuietOnUnrelatedSeries (rules.yaml): no quiet case on series its expression reads",
        "alert Untouched (rules.yaml): no case expects it to fire and no quiet case on series its expression reads",
    ]


def test_a_case_in_a_file_that_does_not_load_the_rule_file_is_not_coverage(
    inventory: ModuleType, tmp_path: Path
) -> None:
    _write(tmp_path / "rules.yaml", {"groups": [{"name": "g", "rules": [_alert("Stranger", "metric_a > 1")]}]})
    _write(tmp_path / "other.yaml", {"groups": [{"name": "g", "rules": [_alert("Other", "metric_o > 1")]}]})
    _write(
        tmp_path / "area_test.yaml",
        {
            "rule_files": ["other.yaml"],
            "tests": [_group(["metric_a"], [_case("Stranger", True), _case("Stranger", False)])],
        },
    )

    assert _problems(inventory, tmp_path) == [
        "alert Other (other.yaml): no case expects it to fire and no quiet case on series its expression reads",
        "alert Stranger (rules.yaml): no case expects it to fire and no quiet case on series its expression reads",
    ]
    results = inventory.assess(inventory.load_rules(tmp_path), inventory.load_groups(tmp_path))
    assert inventory.unloaded_rule_files([item.rule for item in results], inventory.load_groups(tmp_path)) == [
        "rules.yaml"
    ]


def test_a_quiet_case_on_a_series_the_recording_rule_feeds_is_a_near_miss(
    inventory: ModuleType, tmp_path: Path
) -> None:
    _write(
        tmp_path / "rules.yaml",
        {
            "groups": [
                {
                    "name": "g",
                    "rules": [
                        {"record": "slo:ratio", "expr": "sum(rate(raw_total[5m]))"},
                        _alert("ReadsRecorded", "slo:ratio < 0.9"),
                    ],
                }
            ]
        },
    )
    _write(
        tmp_path / "area_test.yaml",
        {
            "rule_files": ["rules.yaml"],
            "tests": [
                _group(
                    ["raw_total"],
                    [_case("ReadsRecorded", True), _case("ReadsRecorded", False)],
                    [{"expr": "slo:ratio", "eval_time": "1m", "exp_samples": [{"labels": "slo:ratio", "value": 1}]}],
                )
            ],
        },
    )

    assert _problems(inventory, tmp_path) == []


def test_a_recording_rule_needs_an_expression_test_that_yields_a_sample(inventory: ModuleType, tmp_path: Path) -> None:
    _write(
        tmp_path / "rules.yaml",
        {
            "groups": [
                {
                    "name": "g",
                    "rules": [
                        {"record": "rec:tested", "expr": "sum(a)"},
                        {"record": "rec:empty_expectation", "expr": "sum(b)"},
                        {"record": "rec:untested", "expr": "sum(c)"},
                    ],
                }
            ]
        },
    )
    sample = [{"labels": "rec:tested", "value": 1}]
    _write(
        tmp_path / "area_test.yaml",
        {
            "rule_files": ["rules.yaml"],
            "tests": [
                _group(
                    ["a", "b"],
                    [],
                    [
                        {"expr": "rec:tested", "eval_time": "1m", "exp_samples": sample},
                        {"expr": "rec:empty_expectation", "eval_time": "1m", "exp_samples": []},
                    ],
                )
            ],
        },
    )

    assert _problems(inventory, tmp_path) == [
        "record rec:empty_expectation (rules.yaml): no promql_expr_test evaluates it to a sample",
        "record rec:untested (rules.yaml): no promql_expr_test evaluates it to a sample",
    ]


def test_an_unfireable_alert_is_exempt_only_while_it_shows_why_and_cannot_fire(
    inventory: ModuleType, tmp_path: Path
) -> None:
    _write(
        tmp_path / "rules.yaml",
        {"groups": [{"name": "g", "rules": [_alert("Dead", "metric_a > 1"), _alert("Alive", "metric_b > 1")]}]},
    )
    exempt = {"Dead": "never fires", "Gone": "no such alert"}
    area = tmp_path / "area_test.yaml"
    alive = _group(["metric_b"], [_case("Alive", True), _case("Alive", False)])

    _write(area, {"rule_files": ["rules.yaml"], "tests": [alive]})
    assert _problems(inventory, tmp_path, exempt) == [
        "Dead is listed as unfireable but has no quiet case showing why",
        "Gone is listed as unfireable but no alert has that name",
    ]

    _write(area, {"rule_files": ["rules.yaml"], "tests": [alive, _group(["metric_a"], [_case("Dead", False)])]})
    assert _problems(inventory, tmp_path, {"Dead": "never fires"}) == []

    _write(area, {"rule_files": ["rules.yaml"], "tests": [alive, _group(["metric_a"], [_case("Dead", True)])]})
    assert _problems(inventory, tmp_path, {"Dead": "never fires"}) == [
        "Dead now has a case that fires: remove it from KNOWN_UNFIREABLE"
    ]


def test_rule_tests_run_on_the_prometheus_that_compose_deploys() -> None:
    deployed = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())["services"]["prometheus"]["image"]
    mutation_harness = (REPO_ROOT / "scripts" / "roadmap" / "unit01_rule_mutation.py").read_text()
    assert f"PROMTOOL_IMAGE ?= {deployed}\n" in MAKEFILE_PATH.read_text()
    assert f'PROMTOOL_IMAGE = "{deployed}"\n' in mutation_harness
