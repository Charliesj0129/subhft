"""The collectors the execution and order modules own must reach /metrics.

``MetricsRegistry.__init__`` unregisters every non-default collector from the
default Prometheus registry. A Counter or Gauge created at module level in a
module imported before that registry is built keeps counting in-process but is
never exported, so any alert over it reads an empty series. These seven were
module-level collectors; the regression is that they are absent from the scrape
output once a fresh registry exists.
"""

from __future__ import annotations

import importlib
import re

import pytest
from prometheus_client import REGISTRY, generate_latest

from hft_platform.observability.metrics import MetricsRegistry

OWNING_MODULES = (
    "hft_platform.execution.mtm",
    "hft_platform.execution.startup_recon",
    "hft_platform.order.halt_canceller",
    "hft_platform.risk.liquidity_gate",
)
IMPORTED_MODULES = [importlib.import_module(module) for module in OWNING_MODULES]

GAUGES = (
    "startup_recon_status",
    "startup_recon_positions_loaded",
    "startup_recon_auto_corrected",
    "startup_recon_not_comparable",
    "portfolio_unrealized_pnl",
    "mtm_unpriced_positions",
)
COUNTERS = ("halt_cancel_orders_total",)
LABELLED_COUNTERS = {"hft_liquidity_gate_checks_total": "liquidity_gate_checks_total"}


@pytest.fixture
def fresh_registry():
    saved = MetricsRegistry._instance
    MetricsRegistry._instance = None
    try:
        yield MetricsRegistry.get()
    finally:
        MetricsRegistry._instance = saved


def _scrape() -> str:
    return generate_latest(REGISTRY).decode()


def _sample_value(scrape: str, name: str) -> float | None:
    match = re.search(rf"^{re.escape(name)} ([0-9eE.+-]+)$", scrape, flags=re.MULTILINE)
    return float(match.group(1)) if match else None


@pytest.mark.parametrize("name", GAUGES + COUNTERS)
def test_collector_is_exported_after_a_fresh_registry(fresh_registry, name):
    assert _sample_value(_scrape(), name) is not None, f"{name} missing from /metrics output"


@pytest.mark.parametrize("name", GAUGES + COUNTERS)
def test_collector_starts_at_zero(fresh_registry, name):
    assert _sample_value(_scrape(), name) == 0.0


@pytest.mark.parametrize("name", GAUGES + COUNTERS)
def test_registry_owns_the_collector(fresh_registry, name):
    assert hasattr(fresh_registry, name)


@pytest.mark.parametrize("name", LABELLED_COUNTERS)
def test_labelled_counter_family_is_exported_after_a_fresh_registry(fresh_registry, name):
    assert f"# TYPE {name} counter" in _scrape()


@pytest.mark.parametrize("name,attr", LABELLED_COUNTERS.items())
def test_registry_owns_the_labelled_counter(fresh_registry, name, attr):
    assert hasattr(fresh_registry, attr)


def test_liquidity_gate_checks_reach_the_scrape_output(fresh_registry):
    from hft_platform.risk.liquidity_gate import LiquidityGate

    gate = LiquidityGate(max_spread_pts=5.0)
    assert gate.check(spread_pts=1.0) is True
    assert gate.check(spread_pts=9.0) is False

    scrape = _scrape()
    assert 'hft_liquidity_gate_checks_total{result="passed"} 1.0' in scrape
    assert 'hft_liquidity_gate_checks_total{result="rejected"} 1.0' in scrape
