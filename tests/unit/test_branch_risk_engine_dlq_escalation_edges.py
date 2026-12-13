"""RiskEngine DLQ drain when StormGuard escalates: covers survive, openers are refused.

A queued command that strictly reduces the strategy's position is a safety
order and must be kept through STORM/HALT; an opener is rejected back to the
strategy. The mid-drain cases cover a guard that escalates while the drain runs.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk.engine import RiskEngine

SCALE = 10_000
CONFIG = """
global_defaults:
  max_price_cap: 5000.0
  tick_size: 0.01
  price_band_ticks: 20
risk:
  max_order_size: 100
  max_position: 200
  max_notional: 10000000
"""


class _EscalatesAfterFirstRead:
    def __init__(self, inner):
        self._inner = inner
        self._reads = 0

    @property
    def state(self):
        self._reads += 1
        return StormGuardState.NORMAL if self._reads == 1 else StormGuardState.STORM

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _order(intent_id: int, side: Side, strategy_id: str = "s1") -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol="2330",
        intent_type=IntentType.NEW,
        side=side,
        price=100 * SCALE,
        qty=1,
        tif=TIF.IOC,
    )


@pytest.fixture
def engine(tmp_path) -> RiskEngine:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    eng = RiskEngine(
        str(cfg),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda symbol, strategy_id: 5,
        rejection_sink=asyncio.Queue(),
    )
    eng._dlq_drain_interval = 1
    eng._dlq_ttl_ns = 600 * 1_000_000_000
    return eng


def _queue(engine: RiskEngine, *intents: OrderIntent):
    for intent in intents:
        engine._order_dlq.append((engine.create_command(intent), time.monotonic_ns()))


def _drained_ids(engine: RiskEngine) -> list[int]:
    ids = []
    while not engine.order_queue.empty():
        ids.append(engine.order_queue.get_nowait().intent.intent_id)
    return ids


def _feedback(engine: RiskEngine) -> list[tuple[str, int]]:
    sink = engine._rejection_sink
    found = []
    while not sink.empty():
        item = sink.get_nowait()
        found.append((item.reason_code, item.intent_id))
    return found


def test_a_dlq_holding_only_reducing_orders_is_replayed_during_storm_without_any_rejection(engine):
    engine.storm_guard.trigger_storm("order_queue_full")
    _queue(engine, _order(1, Side.SELL), _order(2, Side.SELL))
    expired = engine.metrics.risk_dlq_expired_total
    before = expired._value.get()

    engine._drain_order_dlq()

    assert _drained_ids(engine) == [1, 2]
    assert len(engine._order_dlq) == 0
    assert _feedback(engine) == []
    assert expired._value.get() == before


def test_opener_is_refused_and_cover_replayed_when_storm_is_already_active(engine):
    engine.storm_guard.trigger_storm("order_queue_full")
    _queue(engine, _order(1, Side.BUY), _order(2, Side.SELL))

    engine._drain_order_dlq()

    assert _drained_ids(engine) == [2]
    assert _feedback(engine) == [("dlq_storm_cleared", 1)]
    assert len(engine._order_dlq) == 0


def test_halt_clears_every_queued_opener_and_replays_nothing(engine):
    engine.storm_guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")
    _queue(engine, _order(1, Side.BUY), _order(2, Side.BUY))

    engine._drain_order_dlq()

    assert _drained_ids(engine) == []
    assert _feedback(engine) == [("dlq_halt_cleared", 1), ("dlq_halt_cleared", 2)]
    assert len(engine._order_dlq) == 0


def test_escalation_during_the_drain_refuses_the_opener_and_still_replays_the_cover(engine):
    _queue(engine, _order(1, Side.BUY), _order(2, Side.SELL))
    engine.storm_guard = _EscalatesAfterFirstRead(engine.storm_guard)
    expired = engine.metrics.risk_dlq_expired_total
    drained = engine.metrics.risk_dlq_drained_total
    expired_before, drained_before = expired._value.get(), drained._value.get()

    engine._drain_order_dlq()

    assert _feedback(engine) == [("dlq_storm_cleared", 1)]
    assert _drained_ids(engine) == [2]
    assert len(engine._order_dlq) == 0
    assert expired._value.get() == expired_before + 1
    assert drained._value.get() == drained_before + 1


def test_a_cover_that_turns_reducing_during_the_rebuild_is_kept_not_rejected(engine):
    _queue(engine, _order(1, Side.SELL))
    engine.storm_guard = _EscalatesAfterFirstRead(engine.storm_guard)
    answers = iter([False, True, True, True])
    engine._cmd_reduces_position = lambda cmd: next(answers)
    expired = engine.metrics.risk_dlq_expired_total
    before = expired._value.get()

    engine._drain_order_dlq()

    assert _feedback(engine) == []
    assert _drained_ids(engine) == [1]
    assert expired._value.get() == before


def test_escalation_during_the_drain_with_only_openers_empties_the_queue_and_stops(engine):
    _queue(engine, _order(1, Side.BUY), _order(2, Side.BUY))
    engine.storm_guard = _EscalatesAfterFirstRead(engine.storm_guard)

    engine._drain_order_dlq()

    assert _drained_ids(engine) == []
    assert _feedback(engine) == [("dlq_storm_cleared", 1), ("dlq_storm_cleared", 2)]
    assert len(engine._order_dlq) == 0
