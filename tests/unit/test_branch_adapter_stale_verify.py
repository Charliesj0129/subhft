"""Branch tests for stale live-order verification and phantom release (order/adapter.py)."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.order.adapter import OrderAdapter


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
        client.place_order = MagicMock(return_value={"seq_no": "A1", "ord_no": "B2"})
        client.cancel_order = MagicMock(return_value={})
        client.update_order = MagicMock(return_value={})
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


def _intent(
    intent_id: int = 1,
    strategy_id: str = "s1",
    symbol: str = "TMFL6",
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    qty: int = 1,
    price: int = 215_000_000,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=price,
        qty=qty,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1, created_ns: int = 0) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=created_ns,
    )


from hft_platform.order.adapter import (
    _CANCEL_TIMED_OUT,
    _GUARD_TIMEOUT,
    _PENDING_SENTINEL,
    _PhantomEntry,
    _StaleVerify,
)


def _stale_state(age_s: float = 10.0, recancels: int = 0) -> _StaleVerify:
    return _StaleVerify(since=time.monotonic() - age_s, recancels=recancels)


@pytest.mark.asyncio
async def test_settle_stale_verify_drops_key_whose_order_already_ended(adapter):
    key = "s1:1"
    intent = _intent()
    adapter._stale_verify = {key: _stale_state()}
    adapter.live_orders[key] = _PENDING_SENTINEL
    adapter._live_order_intents[key] = (intent, Side.BUY)
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    adapter._call_api = AsyncMock()

    await adapter._settle_stale_verify([])

    assert adapter._stale_verify == {}
    assert adapter.live_orders[key] is _PENDING_SENTINEL
    assert sink.empty()
    adapter._call_api.assert_not_awaited()
    adapter.metrics.live_order_stale_verify_total.labels.assert_called_with(outcome="terminal_during_verify")


@pytest.mark.asyncio
async def test_settle_stale_verify_drops_key_with_no_tracked_intent(adapter):
    key = "s1:2"
    adapter._stale_verify = {key: _stale_state()}
    adapter.live_orders[key] = {"seq_no": "S2"}
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)

    await adapter._settle_stale_verify([])

    assert adapter._stale_verify == {}
    assert key in adapter.live_orders
    assert sink.empty()


def test_release_stale_without_rejection_sink_does_not_zero_the_orders_terminal(adapter):
    key = "s1:1"
    adapter._rejection_sink = None

    adapter._release_stale(key, _intent(), Side.BUY, verified=True, state=_stale_state(), now_mono=time.monotonic())

    assert adapter.order_finished(key) is False


def test_release_stale_with_sink_hands_slot_back_and_marks_order_finished(adapter):
    key = "s1:1"
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)

    adapter._release_stale(key, _intent(), Side.SELL, verified=True, state=_stale_state(), now_mono=time.monotonic())

    feedback = sink.get_nowait()
    assert feedback.reason_code == "live_order_ttl_expired"
    assert feedback.side == Side.SELL
    assert feedback.strategy_id == "s1"
    assert adapter.order_finished(key) is True


def test_release_stale_unverified_counts_the_release_metric(adapter):
    adapter._release_stale("s1:1", _intent(), Side.BUY, verified=False, state=_stale_state(), now_mono=time.monotonic())

    adapter.metrics.live_order_ttl_releases_total.inc.assert_called_once_with()


@pytest.mark.asyncio
async def test_recancel_stale_timeout_leaves_cancel_in_flight(adapter):
    key = "s1:1"
    trade = {"seq_no": "S1"}
    adapter._call_api = AsyncMock(return_value=_CANCEL_TIMED_OUT)
    adapter._audit_log_order = MagicMock()

    await adapter._recancel_stale(key, trade, _intent(), 2)

    assert adapter._is_cancel_inflight(key) is True
    call = adapter._call_api.await_args
    assert call.args == ("cancel_order", adapter.client.cancel_order, trade)
    assert call.kwargs["intent"].intent_type == IntentType.CANCEL
    assert call.kwargs["intent"].target_order_id == key
    assert adapter._audit_log_order.call_args.args[0]["details"] == "attempt=2 result=timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, _GUARD_TIMEOUT], ids=["no_answer", "guard_timeout"])
@pytest.mark.asyncio
async def test_recancel_stale_failure_clears_cancel_in_flight(adapter, answer):
    key = "s1:1"
    adapter._call_api = AsyncMock(return_value=answer)
    adapter._audit_log_order = MagicMock()

    await adapter._recancel_stale(key, {"seq_no": "S1"}, _intent(), 1)

    assert adapter._is_cancel_inflight(key) is False
    assert adapter._audit_log_order.call_args.args[0]["details"] == "attempt=1 result=failed"


@pytest.mark.asyncio
async def test_recancel_stale_exception_is_treated_as_failed_cancel(adapter):
    key = "s1:1"
    adapter._call_api = AsyncMock(side_effect=RuntimeError("sdk down"))
    adapter._audit_log_order = MagicMock()

    await adapter._recancel_stale(key, {"seq_no": "S1"}, _intent(), 1)

    assert adapter._is_cancel_inflight(key) is False
    assert adapter._audit_log_order.call_args.args[0]["details"] == "attempt=1 result=failed"


@pytest.mark.asyncio
async def test_recancel_stale_sent_records_rate_limits_and_keeps_in_flight(adapter):
    key = "s1:1"
    adapter._call_api = AsyncMock(return_value={"ok": True})
    adapter._audit_log_order = MagicMock()
    adapter.rate_limiter = MagicMock()
    adapter.per_symbol_rate_limiter = MagicMock()

    await adapter._recancel_stale(key, {"seq_no": "S1"}, _intent(), 3)

    assert adapter._is_cancel_inflight(key) is True
    adapter.rate_limiter.record.assert_called_once_with()
    adapter.per_symbol_rate_limiter.record.assert_called_once_with("TMFL6")
    assert adapter._audit_log_order.call_args.args[0]["details"] == "attempt=3 result=sent"


@pytest.mark.asyncio
async def test_release_phantoms_skips_record_settled_before_release(adapter):
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    settled = _PhantomEntry(
        monotonic_ts=time.monotonic() - 1_000.0,
        symbol="TMFL6",
        created_ns=1,
        intent=_intent(),
        side=int(Side.BUY),
    )

    released = await adapter._release_phantoms([("s1:1", settled)], 300.0)

    assert released == 0
    assert sink.empty()
    assert len(adapter._get_expired_phantoms()) == 0


@pytest.mark.asyncio
async def test_release_phantoms_releases_registered_record_and_remembers_expiry(adapter):
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    with adapter._phantom_lock:
        key = adapter._register_phantom(_intent(intent_id=5))
        record = adapter._get_phantom_records()[key][0]

    released = await adapter._release_phantoms([(key, record)], 300.0)

    assert released == 1
    feedback = sink.get_nowait()
    assert feedback.reason_code == "phantom_recovery_ttl_expired"
    assert feedback.was_approved is False
    assert adapter.order_finished(key) is True
    assert adapter.get_phantom_candidates() == frozenset()
    assert [entry[1] for entry in adapter._get_expired_phantoms()] == [key]


@pytest.mark.asyncio
async def test_late_place_reporter_trade_without_ids_is_kept_for_ttl_when_no_latency_recorder(adapter):
    adapter.latency = None
    adapter._audit_log_order = MagicMock()
    adapter._spawn_phantom_bind = MagicMock()
    reporter = adapter._late_place_reporter(_intent(), time.perf_counter_ns())

    reporter("trade", {"status": {"order_datetime": "2026-12-04T09:00:00+08:00"}})

    adapter._spawn_phantom_bind.assert_not_called()
    row = adapter._audit_log_order.call_args.args[0]
    assert row["event"] == "late_result"
    assert row["details"].endswith("has_ids=False")
    adapter.metrics.phantom_bound_total.labels.assert_called_with(outcome="kept_for_ttl")
    adapter.metrics.place_order_late_result_total.labels.assert_called_with(kind="trade")


@pytest.mark.asyncio
async def test_late_place_reporter_trade_with_latency_recorder_records_real_duration(adapter):
    adapter.latency = MagicMock()
    adapter._audit_log_order = MagicMock()
    adapter._spawn_phantom_bind = MagicMock()
    start_ns = time.perf_counter_ns() - 5_000_000_000
    reporter = adapter._late_place_reporter(_intent(strategy_id="r47"), start_ns)

    reporter("trade", {"seq_no": "S1"})

    adapter.latency.record.assert_called_once()
    args = adapter.latency.record.call_args
    assert args.args[0] == "api_place_order_late"
    assert args.args[1] >= 5_000_000_000
    assert args.kwargs["strategy_id"] == "r47"
    adapter._spawn_phantom_bind.assert_called_once()
