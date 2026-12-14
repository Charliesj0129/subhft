"""LiquidityGate keeps gating when the Prometheus counter is unavailable.

``MetricsRegistry.get()`` returns None when the registry is not built. The gate is
a risk decision: losing its metric must never change or break the decision.
"""

from __future__ import annotations

import pytest

from hft_platform.risk.liquidity_gate import LiquidityGate


class _SpyCounter:
    def __init__(self) -> None:
        self.incremented: list[str] = []

    def labels(self, *, result: str) -> "_SpyCounter":
        self._result = result
        return self

    def inc(self) -> None:
        self.incremented.append(self._result)


class _SpyRegistry:
    def __init__(self, counter: _SpyCounter) -> None:
        self.liquidity_gate_checks_total = counter


_REGISTRY_GET = "hft_platform.observability.metrics.MetricsRegistry.get"


@pytest.fixture
def no_metrics(monkeypatch):
    monkeypatch.setattr(_REGISTRY_GET, lambda: None)


def test_wide_spread_is_rejected_when_counter_is_unavailable(no_metrics):
    gate = LiquidityGate(max_spread_pts=5.0)

    assert gate.check(spread_pts=5.01) is False
    assert (gate.total_checked, gate.total_rejected) == (1, 1)


def test_tight_spread_is_accepted_when_counter_is_unavailable(no_metrics):
    gate = LiquidityGate(max_spread_pts=5.0)

    assert gate.check(spread_pts=1.0) is True
    assert (gate.total_checked, gate.total_rejected) == (1, 0)


def test_spread_exactly_at_threshold_is_accepted_without_counter(no_metrics):
    gate = LiquidityGate(max_spread_pts=5.0)

    assert gate.check(spread_pts=5.0) is True
    assert gate.total_rejected == 0


def test_zero_spread_is_accepted_without_counter(no_metrics):
    gate = LiquidityGate(max_spread_pts=5.0)

    assert gate.check(spread_pts=0.0) is True


def test_decisions_are_identical_with_and_without_counter(monkeypatch):
    spreads = [0.0, 2.5, 5.0, 5.0001, 40.0]
    monkeypatch.setattr(_REGISTRY_GET, lambda: None)
    without = [LiquidityGate(max_spread_pts=5.0).check(spread_pts=s) for s in spreads]
    spy = _SpyCounter()
    monkeypatch.setattr(_REGISTRY_GET, lambda: _SpyRegistry(spy))
    with_counter = [LiquidityGate(max_spread_pts=5.0).check(spread_pts=s) for s in spreads]

    assert without == with_counter == [True, True, True, False, False]
    assert spy.incremented == ["passed", "passed", "passed", "rejected", "rejected"]
