"""Tests replace the metrics registry only through tests/metrics_registry.py, and what they get is what is exported."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from prometheus_client import REGISTRY, generate_latest

from hft_platform.observability.metrics import MetricsRegistry, get_metrics
from scripts import check_test_quality_patterns as check
from tests.metrics_registry import new_metrics, reset_metrics, stand_in_metrics


def _exports(registry: MetricsRegistry) -> bool:
    registry.clickhouse_table_parts_bytes.labels(database="d", table="t").set(7)
    return b'clickhouse_table_parts_bytes{database="d",table="t"} 7.0' in generate_latest(REGISTRY)


def test_the_registry_that_get_returns_is_exported_after_each_helper():
    first = new_metrics()
    assert MetricsRegistry.get() is first and _exports(first)
    second = new_metrics()
    assert MetricsRegistry.get() is second and _exports(second)
    with stand_in_metrics(None):
        assert get_metrics() is None
    assert _exports(MetricsRegistry.get())
    reset_metrics()
    assert _exports(MetricsRegistry.get())


@pytest.mark.parametrize(
    "line",
    [
        "MetricsRegistry._instance = None",
        "metrics.MetricsRegistry._instance = saved",
        "registry = MetricsRegistry()",
        "monkeypatch.setattr(MetricsRegistry, '_instance', fresh)",
        "patch.object(metrics.MetricsRegistry, '_instance', fresh)",
        "patch('hft_platform.observability.metrics.MetricsRegistry._instance', None)",
    ],
)
def test_a_bypass_is_rejected_and_names_the_replacement(line):
    (found,) = check._collect_metrics_registry_bypasses(Path("tests/unit/test_x.py"), ast.parse(line))
    assert found.startswith("  tests/unit/test_x.py:1 ")
    assert "reset_metrics()" in found


@pytest.mark.parametrize(
    "line",
    [
        "MetricsRegistry.get()",
        "original = MetricsRegistry._instance",
        "patch('hft_platform.risk.engine.MetricsRegistry')",
        "monkeypatch.setattr(MetricsRegistry, 'get', classmethod(boom))",
    ],
)
def test_reading_and_mocking_the_class_are_allowed(line):
    assert check._collect_metrics_registry_bypasses(Path("tests/unit/test_x.py"), ast.parse(line)) == []
