"""RiskEngine.run: loop exit, acknowledgement of dequeued intents, overflow escalation.

The loop is driven by a scripted intent queue so every exit is deterministic:
no sleeps, no task cancellation timing.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, RiskFeedback, Side, StormGuardState
from hft_platform.core import timebase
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


class _ScriptedQueue:
    def __init__(self, script):
        self._script = list(script)
        self.acknowledged = 0

    async def get(self):
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    def task_done(self):
        self.acknowledged += 1


def _intent(intent_id: int = 1, **overrides) -> OrderIntent:
    fields = dict(
        intent_id=intent_id,
        strategy_id="s1",
        symbol="2330",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=100 * SCALE,
        qty=1,
        tif=TIF.ROD,
    )
    fields.update(overrides)
    return OrderIntent(**fields)


def _engine(tmp_path, *, order_queue=None, sink=None) -> RiskEngine:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    engine = RiskEngine(
        str(cfg),
        asyncio.Queue(),
        order_queue if order_queue is not None else asyncio.Queue(),
        position_provider=lambda *_: 0,
        rejection_sink=sink,
    )
    engine._dlq_drain_interval = 10**9
    engine._reject_metric_sample_every = 1
    return engine


def _stop_after(engine: RiskEngine, intent: OrderIntent):
    def stop_and_return():
        engine.running = False
        return intent

    return stop_and_return


async def _drive(engine: RiskEngine, script) -> _ScriptedQueue:
    queue = _ScriptedQueue(script)
    engine.intent_queue = queue
    await asyncio.wait_for(engine.run(), timeout=5)
    return queue


@pytest.mark.asyncio
async def test_run_returns_once_the_running_flag_is_cleared_without_cancellation(tmp_path):
    engine = _engine(tmp_path)

    queue = await _drive(engine, [_stop_after(engine, _intent())])

    assert engine.running is False
    assert queue.acknowledged == 1
    assert engine.order_queue.qsize() == 1
    assert engine.order_queue.get_nowait().intent.intent_id == 1


@pytest.mark.asyncio
async def test_run_survives_a_failing_intent_get_and_does_not_acknowledge_it(tmp_path):
    engine = _engine(tmp_path)
    counter = engine.metrics.risk_engine_error_total.labels(error_type="RuntimeError")
    before = counter._value.get()

    queue = await _drive(engine, [RuntimeError("queue broke"), _stop_after(engine, _intent(2))])

    assert counter._value.get() == before + 1
    assert queue.acknowledged == 1
    assert engine.order_queue.get_nowait().intent.intent_id == 2


@pytest.mark.asyncio
async def test_run_acknowledges_the_dequeued_intent_when_cancelled_during_evaluation(tmp_path):
    engine = _engine(tmp_path)

    def cancelled(intent):
        raise asyncio.CancelledError

    engine.evaluate = cancelled

    queue = await _drive(engine, [_intent()])

    assert queue.acknowledged == 1
    assert engine.order_queue.empty()


@pytest.mark.asyncio
async def test_run_drops_a_ttl_expired_intent_without_a_sink_and_never_evaluates_it(tmp_path):
    engine = _engine(tmp_path)
    evaluated: list[int] = []
    engine.evaluate = lambda intent: evaluated.append(intent.intent_id)
    expired = _intent(ttl_ns=100_000_000, timestamp_ns=timebase.now_ns() - 2_000_000_000)
    counter = engine.metrics.risk_reject_total.labels(strategy="s1", reason="TTL_EXPIRED")
    before = counter._value.get()

    queue = await _drive(engine, [_stop_after(engine, expired)])

    assert evaluated == []
    assert counter._value.get() == before + 1
    assert queue.acknowledged == 1
    assert engine.order_queue.empty()


@pytest.mark.asyncio
async def test_run_sends_ttl_expiry_feedback_to_the_sink_when_one_is_wired(tmp_path):
    sink: asyncio.Queue = asyncio.Queue()
    engine = _engine(tmp_path, sink=sink)
    expired = _intent(ttl_ns=100_000_000, timestamp_ns=timebase.now_ns() - 2_000_000_000)

    await _drive(engine, [_stop_after(engine, expired)])

    feedback = sink.get_nowait()
    assert isinstance(feedback, RiskFeedback)
    assert (feedback.reason_code, feedback.strategy_id, feedback.side) == ("TTL_EXPIRED", "s1", Side.BUY)


@pytest.mark.asyncio
async def test_run_without_a_latency_recorder_still_dispatches_the_order(tmp_path):
    engine = _engine(tmp_path)
    engine.latency = None

    await _drive(engine, [_stop_after(engine, _intent())])

    assert engine.order_queue.qsize() == 1


@pytest.mark.asyncio
async def test_run_records_risk_latency_when_a_recorder_is_wired(tmp_path):
    engine = _engine(tmp_path)
    recorder = MagicMock()
    engine.latency = recorder

    await _drive(engine, [_stop_after(engine, _intent())])

    assert recorder.record.call_count == 1
    assert recorder.record.call_args.args[0] == "risk"
    assert recorder.record.call_args.kwargs["strategy_id"] == "s1"


@pytest.mark.asyncio
async def test_run_evicts_the_oldest_dlq_entry_and_halts_when_the_order_queue_stays_full(tmp_path):
    full_queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    full_queue.put_nowait("occupying the only slot")
    sink: asyncio.Queue = asyncio.Queue()
    engine = _engine(tmp_path, order_queue=full_queue, sink=sink)
    engine._ORDER_DLQ_MAX = 1
    old_cmd = engine.create_command(_intent(100, strategy_id="old_strategy"))
    engine._order_dlq.append((old_cmd, time.monotonic_ns()))
    engine._oq_full_consecutive = engine._oq_full_halt_threshold - 1
    evicted = engine.metrics.risk_dlq_overflow_total
    before = evicted._value.get()

    await _drive(engine, [_stop_after(engine, _intent(7))])

    assert engine.storm_guard.state == StormGuardState.HALT
    assert [cmd.intent.intent_id for cmd, _ in engine._order_dlq] == [7]
    feedback = sink.get_nowait()
    assert (feedback.reason_code, feedback.strategy_id, feedback.was_approved) == (
        "dlq_overflow_evicted",
        "old_strategy",
        True,
    )
    assert evicted._value.get() == before + 1
    assert full_queue.qsize() == 1


@pytest.mark.asyncio
async def test_run_escalates_to_storm_not_halt_on_the_first_full_order_queue(tmp_path):
    full_queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    full_queue.put_nowait("occupying the only slot")
    engine = _engine(tmp_path, order_queue=full_queue)

    await _drive(engine, [_stop_after(engine, _intent(8))])

    assert engine.storm_guard.state == StormGuardState.STORM
    assert engine._oq_full_consecutive == 1
    assert [cmd.intent.intent_id for cmd, _ in engine._order_dlq] == [8]
