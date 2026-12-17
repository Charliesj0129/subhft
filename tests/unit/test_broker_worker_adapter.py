"""OrderAdapter on the persistent broker call pool: the safety properties the thread-per-call code had.

Covers the swap of ``threading.Thread`` per call for ``order/broker_worker.py``: call timeout and late-answer
semantics, per-order exceptions, fail-closed refusal of NEW with feedback and a metric while CANCEL and
FORCE_FLAT still go through, orderly close with an outcome for every queued call, and the two dispatch-window
log lines (``Placing Order``, the pending-fill ``order_id_map_set``) moving to after the broker answer with the
same fields.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.order import adapter as adapter_mod
from hft_platform.order import broker_worker as broker_worker_mod
from hft_platform.order.adapter import _GUARD_TIMEOUT, OrderAdapter
from hft_platform.order.broker_worker import (
    BrokerCallPool,
    BrokerPoolClosed,
    BrokerPoolSaturated,
    BrokerWorkerDied,
    CloseReport,
)


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as get_dlq,
    ):
        registry.get.return_value = MagicMock()
        latency.get.return_value = MagicMock()
        get_dlq.return_value = AsyncMock()
        client = MagicMock()
        client.place_order = MagicMock(return_value={"seq_no": "S1", "ord_no": "O1"})
        client.cancel_order = MagicMock(return_value={"cancelled": True})
        client.update_order = MagicMock(return_value={})
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


class _StubCodec:
    def encode_side(self, side: Any) -> str:
        return "Buy" if side == Side.BUY else "Sell"

    def encode_tif(self, tif: Any) -> str:
        return "IOC" if tif == TIF.IOC else "ROD"

    def encode_price_type(self, price_type: Any) -> str:
        return str(price_type)


@pytest.fixture
def live(adapter):
    adapter._broker_codec = _StubCodec()
    adapter.price_codec = SimpleNamespace(
        descale=lambda symbol, price: price / 10_000,
        scale=lambda symbol, price: int(round(price * 10_000)),
    )
    adapter._metadata = SimpleNamespace(
        exchange=lambda symbol: "TAIFEX",
        product_type=lambda symbol: "Future",
        order_params=lambda symbol: {},
        price_scale=lambda symbol: 10_000,
    )
    return adapter


class _Recorder:
    """Stands in for the module logger and keeps (level, event, fields) in call order."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def record(event: str, **fields: Any) -> None:
            self.events.append((level, event, fields))

        return record

    def named(self, *events: str) -> list[tuple[str, str, dict[str, Any]]]:
        return [e for e in self.events if e[1] in events]


class _InertThreading:
    class Thread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            return None

    def __getattr__(self, name: str) -> Any:
        return getattr(threading, name)


def _intent(
    intent_id: int = 1,
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="s1",
        symbol="TMFL6",
        intent_type=intent_type,
        side=side,
        price=215_000_000,
        qty=1,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=0,
    )


async def _settle(adapter: OrderAdapter) -> None:
    pool = adapter._get_broker_pool()
    for _ in range(4000):
        stats = pool.stats()
        if stats.inflight_new == 0 and stats.inflight_safety == 0:
            return
        await asyncio.sleep(0.001)


async def _saturate_new_lane(adapter: OrderAdapter, gate: threading.Event) -> None:
    adapter._broker_pool = BrokerCallPool(name="bw-adapter-sat", core_workers=1, max_new=1, max_safety=2)
    started = threading.Event()

    def stuck() -> None:
        started.set()
        gate.wait(10.0)

    waiter = asyncio.ensure_future(adapter._run_blocking_call(stuck))
    for _ in range(5000):
        if started.is_set():
            break
        await asyncio.sleep(0.001)
    assert started.is_set()
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter
    assert adapter._get_broker_pool().stats().inflight_new == 1


@pytest.mark.asyncio
async def test_run_blocking_call_reuses_one_pool_thread_instead_of_starting_a_thread_per_call(adapter):
    adapter._broker_pool = BrokerCallPool(name="bw-adapter-reuse", core_workers=1)
    idents = []
    for _ in range(20):
        idents.append(await adapter._run_blocking_call(threading.get_ident))
        await _settle(adapter)

    assert len(set(idents)) == 1
    assert idents[0] != threading.get_ident()
    assert adapter._get_broker_pool().stats().submitted == 20


@pytest.mark.asyncio
async def test_a_timed_out_call_stays_counted_and_does_not_block_the_next_call(adapter):
    gate = threading.Event()
    adapter._broker_pool = BrokerCallPool(name="bw-adapter-next", core_workers=1, max_new=4)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter._run_blocking_call(gate.wait, 10.0, _track_broker=True), timeout=0.02)
        assert adapter._broker_stall.inflight() == 1
        assert adapter._get_broker_pool().stats().inflight_new == 1

        result = await asyncio.wait_for(adapter._run_blocking_call(lambda: 7), timeout=5.0)

        assert result == 7
        assert adapter._get_broker_pool().stats().threads == 2
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_a_late_answer_reaches_the_callback_on_the_loop_thread(adapter):
    gate = threading.Event()
    seen: list[tuple[str, Any, int]] = []
    delivered = asyncio.Event()
    loop_ident = threading.get_ident()

    def late(kind: str, value: Any) -> None:
        seen.append((kind, value, threading.get_ident()))
        delivered.set()

    def slow() -> str:
        gate.wait(10.0)
        return "TRADE"

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(adapter._run_blocking_call(slow, _on_late=late), timeout=0.02)
    gate.set()
    await asyncio.wait_for(delivered.wait(), timeout=5.0)

    assert seen == [("trade", "TRADE", loop_ident)]


@pytest.mark.asyncio
async def test_a_broker_exception_reaches_the_waiter_as_the_same_object(adapter):
    boom = ValueError("sdk rejected the order")

    def raising() -> None:
        raise boom

    with pytest.raises(ValueError) as caught:
        await adapter._run_blocking_call(raising, _track_broker=True)

    assert caught.value is boom
    assert adapter._broker_stall.inflight() == 0


@pytest.mark.asyncio
async def test_call_api_refuses_a_new_order_when_the_new_lane_is_saturated(adapter):
    gate = threading.Event()
    try:
        await _saturate_new_lane(adapter, gate)
        place = MagicMock(return_value={"seq_no": "S9"})

        result = await adapter._call_api("place_order", place, intent=_intent(intent_id=9))

        assert result is _GUARD_TIMEOUT
        place.assert_not_called()
        adapter.metrics.order_local_reject_total.labels.assert_called_with(reason="broker_worker_saturated")
        adapter.metrics.order_local_reject_total.labels.return_value.inc.assert_called_once_with()
        assert adapter._consecutive_session_errors == 0
        assert adapter._broker_stall.inflight() == 0
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_call_api_lets_cancel_and_force_flat_through_a_saturated_new_lane(adapter):
    gate = threading.Event()
    try:
        await _saturate_new_lane(adapter, gate)
        cancel_fn = MagicMock(return_value={"cancelled": "yes"})
        flat_fn = MagicMock(return_value={"seq_no": "F1"})

        cancelled = await adapter._call_api(
            "cancel_order",
            cancel_fn,
            {"seq_no": "S1"},
            intent=_intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id="s1:1"),
        )
        flattened = await adapter._call_api(
            "place_order", flat_fn, intent=_intent(intent_id=3, intent_type=IntentType.FORCE_FLAT)
        )

        assert cancelled == {"cancelled": "yes"}
        assert flattened == {"seq_no": "F1"}
        assert adapter._get_broker_pool().stats().refused_saturated == 0
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_amend_is_refused_like_a_new_order_when_the_new_lane_is_saturated(adapter):
    gate = threading.Event()
    try:
        await _saturate_new_lane(adapter, gate)
        update = MagicMock(return_value={})

        result = await adapter._call_api(
            "update_order",
            update,
            {"seq_no": "S1"},
            intent=_intent(intent_id=4, intent_type=IntentType.AMEND, target_order_id="s1:1"),
        )

        assert result is _GUARD_TIMEOUT
        update.assert_not_called()
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_the_clients_own_cancel_order_rides_the_safety_lane_without_a_flag(adapter):
    gate = threading.Event()
    try:
        await _saturate_new_lane(adapter, gate)

        cancelled = await adapter._run_blocking_call(adapter.client.cancel_order, {"seq_no": "S1"}, _track_broker=True)
        with pytest.raises(BrokerPoolSaturated):
            await adapter._run_blocking_call(lambda: 1, _track_broker=True)

        assert cancelled == {"cancelled": True}
        assert adapter._broker_stall.inflight() == 0
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_dispatch_of_a_new_order_refused_by_the_pool_releases_the_slot_with_feedback(live):
    gate = threading.Event()
    sink: asyncio.Queue = asyncio.Queue()
    live.set_rejection_sink(sink)
    try:
        await _saturate_new_lane(live, gate)

        ok = await live._dispatch_to_api(_cmd(_intent(intent_id=5)))

        assert ok is False
        live.client.place_order.assert_not_called()
        assert "s1:5" not in live.live_orders
        feedback = sink.get_nowait()
        assert (feedback.strategy_id, feedback.intent_id, feedback.reason_code) == ("s1", 5, "api_timeout")
        assert feedback.was_approved is False
        live.metrics.order_local_reject_total.labels.assert_called_with(reason="broker_worker_saturated")
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_a_lost_worker_is_booked_as_an_unknown_outcome_with_a_phantom_and_no_retry(adapter):
    intent = _intent(intent_id=8)
    adapter._run_blocking_call = AsyncMock(side_effect=BrokerWorkerDied("worker lost"))

    result = await adapter._call_api("place_order", MagicMock(), intent=intent)

    assert result is None
    assert adapter._run_blocking_call.await_count == 1
    assert adapter._is_outcome_unknown(BrokerWorkerDied("x")) is True
    assert adapter._has_phantom_for(intent) is True
    adapter.metrics.order_outcome_unknown_total.labels.assert_called_with(op="place_order")


@pytest.mark.asyncio
async def test_a_call_rejected_unstarted_at_close_is_not_an_unknown_outcome(adapter):
    assert adapter._is_outcome_unknown(BrokerPoolClosed("closed")) is False
    assert adapter._is_outcome_unknown(BrokerPoolSaturated("full")) is False


@pytest.mark.asyncio
async def test_close_broker_pool_rejects_a_queued_call_with_an_outcome_and_refuses_later_ones(adapter, monkeypatch):
    adapter._broker_pool = BrokerCallPool(name="bw-adapter-close", core_workers=1)
    monkeypatch.setattr(broker_worker_mod, "threading", _InertThreading())
    ran = threading.Event()
    waiter = asyncio.ensure_future(adapter._run_blocking_call(ran.set, _track_broker=True))
    await asyncio.sleep(0)
    assert adapter._broker_stall.inflight() == 1

    report = adapter.close_broker_pool(0)

    assert report == CloseReport(rejected=1, still_running=0)
    with pytest.raises(BrokerPoolClosed):
        await asyncio.wait_for(waiter, timeout=5.0)
    assert not ran.is_set()
    assert adapter._broker_stall.inflight() == 0
    with pytest.raises(BrokerPoolClosed):
        await adapter._run_blocking_call(lambda: 1)


@pytest.mark.asyncio
async def test_run_starts_the_core_broker_threads_before_the_first_order(adapter):
    adapter._broker_pool = BrokerCallPool(name="bw-adapter-prestart", core_workers=2)

    class _StoppingQueue:
        async def get(self) -> None:
            adapter.running = False
            raise asyncio.TimeoutError

    adapter.order_queue = _StoppingQueue()
    adapter._api_worker = AsyncMock()

    await adapter.run()

    assert adapter._get_broker_pool().stats().threads == 2


@pytest.mark.asyncio
async def test_placing_order_and_pending_fill_logs_follow_the_broker_call_with_the_same_fields(live, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(adapter_mod, "logger", recorder)
    seen_at_entry: list[Any] = []

    def place(**kwargs: Any) -> dict[str, str]:
        seen_at_entry.extend(recorder.named("Placing Order", "order_id_map_set"))
        seen_at_entry.append(kwargs["custom_field"])
        return {"seq_no": "S1", "ord_no": "O1"}

    live.client.place_order = place
    intent = _intent(intent_id=1)

    ok = await live._dispatch_to_api(_cmd(intent))

    assert ok is True
    token = seen_at_entry[-1]
    assert seen_at_entry[:-1] == []
    placing, mapping = recorder.named("Placing Order", "order_id_map_set")[:2]
    assert placing == (
        "info",
        "Placing Order",
        {"symbol": "TMFL6", "price": 215_000_000, "qty": 1, "side": Side.BUY},
    )
    assert mapping[0] == "debug"
    assert mapping[2]["token"] == token
    assert mapping[2]["order_key"] == "s1:1"
    assert mapping[2]["source"] == "register_pending_fill"
    assert mapping[2]["state"] == "live"
    assert mapping[2]["t_ns"] == live._get_order_id_meta()[token][0]
    assert set(mapping[2]) == {"token", "order_key", "source", "t_ns", "state"}
    assert recorder.events.index(placing) < recorder.events.index(mapping)


@pytest.mark.asyncio
async def test_each_dispatch_logs_placing_order_once_and_the_pending_fill_mapping_once(live, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(adapter_mod, "logger", recorder)

    for i in range(1, 4):
        assert await live._dispatch_to_api(_cmd(_intent(intent_id=i), cmd_id=i)) is True

    assert len(recorder.named("Placing Order")) == 3
    pending = [e for e in recorder.named("order_id_map_set") if e[2]["source"] == "register_pending_fill"]
    assert [e[2]["order_key"] for e in pending] == ["s1:1", "s1:2", "s1:3"]
    assert live._deferred_logs == type(live._deferred_logs)()


@pytest.mark.asyncio
async def test_placing_order_is_still_logged_when_the_order_is_rejected_before_the_broker_call(live, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(adapter_mod, "logger", recorder)
    bad = _intent(intent_id=6, price_type="MKT", tif=TIF.LIMIT)

    ok = await live._dispatch_to_api(_cmd(bad, cmd_id=6))

    assert ok is False
    live.client.place_order.assert_not_called()
    assert [e[1] for e in recorder.named("Placing Order", "Rejecting invalid order type")] == [
        "Rejecting invalid order type",
        "Placing Order",
    ]
    assert len(recorder.named("order_id_map_set")) == 1


def test_a_deferred_mapping_log_carries_the_same_fields_as_an_immediate_one(adapter, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(adapter_mod, "logger", recorder)

    adapter._set_order_id_mapping("TOKEN1", "s1:1", source="unit", created_ns=123)
    adapter._set_order_id_mapping("TOKEN1", "s1:1", source="unit", created_ns=123, defer_log=True)
    assert len(recorder.events) == 1
    adapter._flush_deferred_logs()

    assert len(recorder.events) == 2
    assert recorder.events[0] == recorder.events[1]
    assert recorder.events[0][2] == {
        "token": "TOKEN1",
        "order_key": "s1:1",
        "source": "unit",
        "t_ns": 123,
        "state": "live",
    }
    assert adapter.order_id_map["TOKEN1"] == "s1:1"


def test_deferred_logs_flush_in_order_without_dropping_any_when_the_buffer_fills(adapter, monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(adapter_mod, "logger", recorder)
    total = adapter_mod._DEFERRED_LOG_CAP * 2 + 5

    for i in range(total):
        adapter._defer_log("info", "tick", {"n": i})
    adapter._flush_deferred_logs()

    assert [e[2]["n"] for e in recorder.events] == list(range(total))
    assert len(adapter._deferred_logs) == 0
