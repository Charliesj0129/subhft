"""Money and recovery decisions must not depend on whether a metrics registry is available.

The collectors these modules write now live in MetricsRegistry. Tests and tools that run without one replace
MetricsRegistry.get with a function returning None; a gate decision, a mark-to-market snapshot or a HALT cancel must
come out the same, and must not raise.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, StormGuardState
from hft_platform.execution.mtm import MarkToMarketCalculator
from hft_platform.execution.positions import Position, PositionStore
from hft_platform.order.halt_canceller import cancel_all_live_orders
from hft_platform.risk.liquidity_gate import LiquidityGate

SCALE = 10_000


@pytest.fixture
def no_registry(monkeypatch):
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: None)


def _store(positions: dict[str, Position]) -> PositionStore:
    store = PositionStore.__new__(PositionStore)
    store.positions = dict(positions)
    store._fill_lock = threading.Lock()
    store._recovery_positions = {}
    return store


def test_liquidity_gate_decides_the_same_without_a_registry(no_registry) -> None:
    gate = LiquidityGate(max_spread_pts=5.0)
    assert gate.check(spread_pts=1.0) is True
    assert gate.check(spread_pts=5.0) is True
    assert gate.check(spread_pts=9.0) is False


def test_mark_to_market_snapshot_without_a_registry_still_reports_the_book(no_registry) -> None:
    priced = Position("acc", "strat", "SYM1")
    priced.net_qty = 2
    priced.avg_price_scaled = 100 * SCALE
    unpriced = Position("acc", "strat", "SYM2")
    unpriced.net_qty = 1
    unpriced.avg_price_scaled = 50 * SCALE
    store = _store({"acc:strat:SYM1": priced, "acc:strat:SYM2": unpriced})
    calc = MarkToMarketCalculator(store, {"SYM1": 103 * SCALE}.get)

    snap = calc.snapshot()

    assert snap.total_scaled == 3 * SCALE * 2
    assert snap.priced == 1
    assert snap.unpriced == 1


@pytest.mark.asyncio
async def test_halt_cancel_enqueues_every_order_without_a_registry(no_registry) -> None:
    adapter = SimpleNamespace(
        live_orders={"strat_a:1": {"status": "open"}, "strat_b:2": {"status": "open"}},
        _live_orders_lock=asyncio.Lock(),
        order_queue=asyncio.Queue(maxsize=16),
    )

    count = await cancel_all_live_orders(adapter, SimpleNamespace(state=StormGuardState.HALT))

    assert count == 2
    kinds = [adapter.order_queue.get_nowait().intent.intent_type for _ in range(2)]
    assert kinds == [IntentType.CANCEL, IntentType.CANCEL]
