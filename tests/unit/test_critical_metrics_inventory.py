"""The critical metric inventory is checked against the registry, the alert rules, the scrape config and the tests."""

from __future__ import annotations

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_module():
    path = ROOT / "scripts" / "critical_metrics_check.py"
    spec = importlib.util.spec_from_file_location("critical_metrics_check_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()


@pytest.fixture(scope="module")
def inventory():
    return mod.load_inventory(ROOT)


def _codes(inventory, subject=None):
    violations, _ = mod.evaluate(ROOT, inventory, exposure=False)
    return {v.code for v in violations if subject is None or v.subject == subject}


def _mutated(inventory, name, **changes):
    changed = copy.deepcopy(inventory)
    changed["metrics"][name].update(changes)
    return changed


@pytest.mark.timeout(60)
def test_the_real_inventory_passes_every_check_including_the_exposition(inventory):
    violations, summary = mod.evaluate(ROOT, inventory)

    assert [(v.code, v.subject) for v in violations] == []
    assert summary["metrics"] == len(inventory["metrics"]) and summary["metrics_clean"] == summary["metrics"]


def test_every_domain_the_task_names_has_a_failure_mode(inventory):
    domains = {m["domain"] for m in inventory["failure_modes"]}

    assert {
        "orders",
        "risk",
        "fills",
        "positions",
        "stormguard",
        "reconciliation",
        "feed",
        "recorder_wal",
        "broker_sessions",
        "recovery",
    } <= domains


def test_a_failure_mode_with_no_metric_must_say_why_it_is_uncovered(inventory):
    broken = copy.deepcopy(inventory)
    broken["failure_modes"].append({"id": "X-1", "domain": "orders", "failure": "something breaks"})

    assert "failure_mode_mapping" in _codes(broken, "X-1")


def test_a_metric_no_failure_mode_names_is_an_orphan(inventory):
    broken = copy.deepcopy(inventory)
    broken["metrics"]["order_reject_total"] = copy.deepcopy(broken["metrics"]["order_reject_total"])
    broken["failure_modes"] = [
        m for m in broken["failure_modes"] if "order_reject_total" not in (m.get("metrics") or [])
    ]

    assert "metric_without_failure_mode" in _codes(broken, "order_reject_total")


def test_a_metric_the_registry_does_not_define_is_reported(inventory):
    broken = copy.deepcopy(inventory)
    broken["metrics"]["no_such_metric_total"] = copy.deepcopy(broken["metrics"]["order_reject_total"])
    broken["failure_modes"][0]["metrics"] = [*broken["failure_modes"][0]["metrics"], "no_such_metric_total"]

    assert "metric_not_defined" in _codes(broken, "no_such_metric_total")


def test_a_producer_file_that_never_writes_the_metric_is_reported(inventory):
    broken = _mutated(inventory, "order_reject_total", producers=["src/hft_platform/observability/metrics_server.py"])

    assert "producer_not_traced" in _codes(broken, "order_reject_total")


def test_a_registry_metric_written_only_while_the_registry_is_built_has_no_producer(inventory):
    assert "no_producer" not in _codes(inventory)
    scan = mod._load_scan(ROOT)
    defs, writers, _ = mod._registry_facts(ROOT, scan)
    init_only = [a for a, sites in writers.items() if sites and all(w.registry_init for w in sites)]

    assert [defs[a].name for a in init_only if defs[a].name in inventory["metrics"]] == []


def test_a_metric_the_loader_scrape_filter_drops_is_reported(inventory):
    broken = _mutated(inventory, "order_reject_total", process="wal-loader")

    assert "dropped_by_scrape_filter" in _codes(broken, "order_reject_total")


def test_the_loader_keeps_the_wal_and_dlq_families_the_inventory_assigns_to_it(inventory):
    loader = [n for n, e in inventory["metrics"].items() if e["process"] == "wal-loader"]

    assert loader and all(n.startswith(("wal_", "dlq_")) for n in loader)
    assert "dropped_by_scrape_filter" not in _codes(inventory)


def test_an_alert_that_does_not_read_the_metric_is_not_a_consumer(inventory):
    broken = _mutated(inventory, "order_reject_total", consumers=["alert:HFTEngineDown"])

    assert "consumer_not_reading" in _codes(broken, "order_reject_total")


def test_a_metric_nothing_reads_must_say_so(inventory):
    broken = _mutated(inventory, "order_reject_total", consumers=[])

    assert "metric_consumer" in _codes(broken, "order_reject_total")


def test_a_driver_that_does_not_exist_or_does_not_name_the_metric_is_reported(inventory):
    missing = _mutated(
        inventory, "kill_switch_active", driven_by=["tests/unit/test_kill_switch_active_metric.py::nope"]
    )
    unrelated = _mutated(
        inventory,
        "kill_switch_active",
        driven_by=["tests/unit/test_fills_total_metric.py::test_fills_total_counter_increments"],
    )

    assert "driver_missing" in _codes(missing, "kill_switch_active")
    assert "driver_does_not_name_metric" in _codes(unrelated, "kill_switch_active")


def test_a_metric_needs_a_driver_or_a_reason_it_has_none(inventory):
    broken = _mutated(inventory, "kill_switch_active", driven_by=[])

    assert "metric_driver" in _codes(broken, "kill_switch_active")


def test_a_series_read_by_a_critical_alert_must_be_inventoried(inventory):
    broken = copy.deepcopy(inventory)
    del broken["metrics"]["stormguard_mode"]
    for mode in broken["failure_modes"]:
        if mode.get("metrics"):
            mode["metrics"] = [m for m in mode["metrics"] if m != "stormguard_mode"]

    assert "critical_alert_series_not_inventoried" in _codes(broken, "stormguard_mode")


def test_a_collector_built_outside_the_registry_must_be_inventoried_or_declared_non_critical(inventory):
    broken = copy.deepcopy(inventory)
    broken["non_critical_collectors"] = []

    assert "collector_not_inventoried" in _codes(broken)


def test_the_collectors_built_outside_the_registry_are_built_after_it_not_at_import(inventory):
    scan = mod._load_scan(ROOT)
    _, _, built = mod._registry_facts(ROOT, scan)

    assert built and [b for b in built if b[3]] == []


def test_a_child_that_alerts_need_at_zero_is_checked_against_a_built_registry(inventory):
    broken = _mutated(inventory, "order_actions_total", zero_children=[{"type": "no_such_type"}])

    violations, _ = mod.evaluate(ROOT, broken)

    assert [v.code for v in violations if v.subject == "order_actions_total"] == ["zero_child_missing"]


def test_the_closed_label_sets_alerts_read_through_increase_exist_at_zero_after_start(inventory):
    from prometheus_client import REGISTRY

    from hft_platform.observability.metrics import MetricsRegistry

    MetricsRegistry()
    for name in ("feed_symbol_config_reload_total", "feed_resubscribe_total", "recorder_exec_drops_total"):
        spec = inventory["metrics"][name]["zero_children"]
        label = next(iter(spec[0]))
        for child in spec:
            assert REGISTRY.get_sample_value(name, {label: child[label]}) == 0.0, (name, child)


def test_the_probe_proves_a_driver_wrote_the_metric_from_src(inventory, tmp_path):
    small = {
        "metrics": {
            "kill_switch_active": {
                k: v for k, v in inventory["metrics"]["kill_switch_active"].items() if k in ("driven_by",)
            }
        }
    }
    scan = mod._load_scan(ROOT)
    defs, _, _ = mod._registry_facts(ROOT, scan)
    by_name = {d.name: d for d in defs.values()}

    violations, proof = mod.run_drivers(ROOT, small, by_name, 1, tmp_path)

    assert violations == []
    assert proof["kill_switch_active"]["writes"] >= 1


def test_a_driver_that_passes_without_writing_the_metric_is_reported(tmp_path):
    small = {
        "metrics": {
            "kill_switch_active": {
                "driven_by": ["tests/unit/test_fills_total_metric.py::test_fills_total_counter_increments"]
            }
        }
    }
    scan = mod._load_scan(ROOT)
    defs, _, _ = mod._registry_facts(ROOT, scan)
    by_name = {d.name: d for d in defs.values()}

    violations, _ = mod.run_drivers(ROOT, small, by_name, 1, tmp_path)

    assert [v.code for v in violations] == ["driver_did_not_write"]
