"""Real code paths against a real MetricsRegistry: the sample of a critical metric moves when the decision it reports is made."""

from __future__ import annotations

import pytest
from prometheus_client import REGISTRY

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import PositionStore
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.risk.storm_guard import StormGuard, StormGuardState


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> MetricsRegistry:
    fresh = MetricsRegistry()
    monkeypatch.setattr(MetricsRegistry, "_instance", fresh)
    return fresh


def _fill(side: Side, price: int, fill_id: str) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        order_id="O-1",
        symbol="TXFE6",
        side=side,
        qty=1,
        price=price,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
        strategy_id="S1",
        account_id="ACC",
    )


def test_a_closing_fill_moves_the_realized_pnl_samples(registry: MetricsRegistry) -> None:
    store = PositionStore()
    assert REGISTRY.get_sample_value("portfolio_total_pnl") in (None, 0.0)

    store.on_fill(_fill(Side.BUY, 1_800_000, "F-1"))
    store.on_fill(_fill(Side.SELL, 1_810_000, "F-2"))

    assert REGISTRY.get_sample_value("portfolio_total_pnl") > 0
    assert REGISTRY.get_sample_value("position_pnl_realized", {"strategy": "S1", "symbol": "TXFE6"}) > 0


def test_a_feed_gap_escalates_stormguard_and_the_mode_and_transition_samples_follow(
    registry: MetricsRegistry,
) -> None:
    guard = StormGuard()
    before = REGISTRY.get_sample_value("stormguard_transitions_total", {"direction": "escalation"}) or 0.0

    state = guard.update(feed_gap_s=10_000.0)

    assert state == StormGuardState.STORM
    assert REGISTRY.get_sample_value("stormguard_mode", {"strategy": "system"}) == 2.0
    assert (REGISTRY.get_sample_value("stormguard_transitions_total", {"direction": "escalation"}) or 0.0) > before
