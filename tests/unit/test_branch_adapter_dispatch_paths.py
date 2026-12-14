"""Branch tests for OrderAdapter pre-dispatch and broker-dispatch paths (order/adapter.py).

Covers fail-closed behaviour around the broker boundary: unknown intents, broker
errors, guard timeouts, sparse metadata, dedup release and gateway exposure release.
"""

from __future__ import annotations

import asyncio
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


from hft_platform.gateway.exposure import ExposureKey
from hft_platform.order.adapter import _CANCEL_TIMED_OUT, _GUARD_TIMEOUT
from hft_platform.order.deadletter import RejectionReason


class _StubCodec:
    def encode_side(self, side: Any) -> str:
        return "Buy" if side == Side.BUY else "Sell"

    def encode_tif(self, tif: Any) -> str:
        return "IOC" if tif == TIF.IOC else "ROD"

    def encode_price_type(self, price_type: Any) -> str:
        return str(price_type)


def _store(net_by_symbol: dict[str, int]) -> SimpleNamespace:
    return SimpleNamespace(net_qty_for_symbol=lambda symbol: net_by_symbol.get(symbol, 0), positions={})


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


@pytest.mark.asyncio
async def test_dispatch_new_registers_intent_with_explanation_assembler(live):
    assembler = MagicMock()
    live.set_explanation_assembler(assembler)
    live._call_api = AsyncMock(return_value={"seq_no": "S1", "ord_no": "B1"})
    intent = _intent(trace_id="trace-1", reason="alpha", decision_price=214_990_000)

    ok = await live._dispatch_to_api(_cmd(intent))

    assert ok is True
    assembler.on_intent.assert_called_once()
    kwargs = assembler.on_intent.call_args.kwargs
    assert kwargs["client_order_id"] == "s1:1"
    assert kwargs["trace_id"] == "trace-1"
    assert kwargs["intent_payload"]["intent_type"] == "NEW"
    assert kwargs["intent_payload"]["price"] == 215_000_000
    assert kwargs["intent_payload"]["decision_price"] == 214_990_000
    assert live.live_orders["s1:1"] == {"seq_no": "S1", "ord_no": "B1"}
    assert "s1:1" not in live._pending_order_keys


@pytest.mark.asyncio
async def test_dispatch_new_assembler_failure_does_not_fail_the_order(live):
    assembler = MagicMock()
    assembler.on_intent.side_effect = RuntimeError("assembler down")
    live.set_explanation_assembler(assembler)
    live._call_api = AsyncMock(return_value={"seq_no": "S1"})

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is True
    assert live.live_orders["s1:1"] == {"seq_no": "S1"}


@pytest.mark.asyncio
async def test_dispatch_cmd_map_full_of_live_orders_evicts_nothing(live):
    live._cmd_map_max_size = 2
    live._cmd_created_ns_map = {"s1:a": 1, "s1:b": 2}
    live.live_orders = {"s1:a": {"seq_no": "A"}, "s1:b": {"seq_no": "B"}}
    live._call_api = AsyncMock(return_value={"seq_no": "S1"})

    ok = await live._dispatch_to_api(_cmd(_intent(intent_id=3), created_ns=0))

    assert ok is True
    assert live._cmd_created_ns_map == {"s1:a": 1, "s1:b": 2}


@pytest.mark.asyncio
async def test_dispatch_cmd_map_full_evicts_only_entries_of_ended_orders(live):
    live._cmd_map_max_size = 2
    live._cmd_created_ns_map = {"s1:old": 1, "s1:a": 2}
    live._cmd_tca_map = {"s1:old": (1, 1)}
    live.live_orders = {"s1:a": {"seq_no": "A"}}
    live._call_api = AsyncMock(return_value={"seq_no": "S1"})

    await live._dispatch_to_api(_cmd(_intent(intent_id=3), created_ns=0))

    assert live._cmd_created_ns_map == {"s1:a": 2}
    assert "s1:old" not in live._cmd_tca_map


@pytest.mark.asyncio
async def test_dispatch_new_broker_error_clears_placeholder_and_arms_breakers(live):
    live._call_api = AsyncMock(side_effect=OSError("socket reset"))

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is False
    assert "s1:1" not in live.live_orders
    assert "s1:1" not in live._pending_order_keys
    assert "s1:1" not in live._live_order_intents
    assert live._pending_fill_index == {}
    assert live.circuit_breaker.failure_count == 1
    live.metrics.order_reject_total.inc.assert_called()


@pytest.mark.asyncio
async def test_dispatch_cancel_broker_error_clears_cancel_in_flight_marker(live):
    target = "s1:1"
    live.live_orders[target] = {"seq_no": "S1"}
    live._call_api = AsyncMock(side_effect=ConnectionError("down"))
    cancel = _intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target)

    ok = await live._dispatch_to_api(_cmd(cancel, cmd_id=2))

    assert ok is False
    assert live._is_cancel_inflight(target) is False
    assert live.live_orders[target] == {"seq_no": "S1"}
    assert live.circuit_breaker.failure_count == 1


@pytest.mark.asyncio
async def test_dispatch_cancel_timed_out_keeps_cancel_in_flight(live):
    target = "s1:1"
    live.live_orders[target] = {"seq_no": "S1"}
    live._call_api = AsyncMock(return_value=_CANCEL_TIMED_OUT)
    cancel = _intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id=target)

    ok = await live._dispatch_to_api(_cmd(cancel, cmd_id=2))

    assert ok is False
    assert live._is_cancel_inflight(target) is True


@pytest.mark.asyncio
async def test_dispatch_unknown_intent_type_never_reaches_the_broker(live):
    live._call_api = AsyncMock(return_value={"seq_no": "S1"})
    live._emit_trace = MagicMock()
    live._audit_log_order = MagicMock()
    weird = _intent(intent_type=99)

    ok = await live._dispatch_to_api(_cmd(weird))

    assert ok is False
    live._dlq.add.assert_awaited_once()
    rejection = live._dlq.add.await_args.kwargs
    assert rejection["reason"] == RejectionReason.UNKNOWN
    assert rejection["intent_type"] == "99"
    assert rejection["error_message"] == "unsupported_intent_type"
    live.metrics.order_reject_total.inc.assert_called_once_with()
    audit = live._audit_log_order.call_args.args[0]
    assert audit["event"] == "dispatch_rejected"
    assert audit["reason"] == "unsupported_intent_type"
    assert audit["intent_type"] == "99"
    assert "order_dispatch_ok" not in [call.args[0] for call in live._emit_trace.call_args_list]
    live._call_api.assert_not_awaited()
    assert live.live_orders == {}
    assert live._pending_order_keys == set()


@pytest.mark.asyncio
async def test_dispatch_force_flat_with_sparse_metadata_and_client_defaults_exchange_to_tse(live):
    live._metadata = SimpleNamespace(price_scale=lambda symbol: 10_000)
    live.client = SimpleNamespace(mode="simulation", activate_ca=False, place_order=MagicMock())
    live.position_store = _store({"TMFL6": 2})
    live._call_api = AsyncMock(return_value={"seq_no": "F1"})
    flat = _intent(intent_id=7, intent_type=IntentType.FORCE_FLAT, side=Side.BUY, qty=1, price=0)

    ok = await live._dispatch_to_api(_cmd(flat, cmd_id=7))

    assert ok is True
    call = live._call_api.await_args
    assert call.args[0] == "place_order"
    assert call.kwargs["contract_code"] == "TMFL6"
    assert call.kwargs["exchange"] == "TSE"
    assert call.kwargs["product_type"] is None
    assert call.kwargs["action"] == "Sell"
    assert call.kwargs["qty"] == 2
    assert call.kwargs["price"] == 930.0
    assert "price_type" in call.kwargs
    assert live.live_orders["s1:7"] == {"seq_no": "F1"}


@pytest.mark.asyncio
async def test_dispatch_force_flat_guard_timeout_keeps_pending_fill_for_late_ack(live):
    live.position_store = _store({"TMFL6": -3})
    live._call_api = AsyncMock(return_value=_GUARD_TIMEOUT)
    flat = _intent(intent_id=8, intent_type=IntentType.FORCE_FLAT, price=215_000_000)

    ok = await live._dispatch_to_api(_cmd(flat, cmd_id=8))

    assert ok is False
    assert "s1:8" not in live.live_orders
    assert live._pending_fill_index == {"TMFL6:BUY": ["s1:8"]}
    assert "s1:8" in live._pending_fill_registered_at


@pytest.mark.asyncio
async def test_dispatch_force_flat_no_answer_drops_pending_fill(live):
    live.position_store = _store({"TMFL6": -3})
    live._call_api = AsyncMock(return_value=None)
    flat = _intent(intent_id=8, intent_type=IntentType.FORCE_FLAT, price=215_000_000)

    ok = await live._dispatch_to_api(_cmd(flat, cmd_id=8))

    assert ok is False
    assert "s1:8" not in live.live_orders
    assert live._pending_fill_index == {}


@pytest.mark.asyncio
async def test_execute_cancel_unexpected_error_propagates_without_dedup_commit(adapter):
    adapter._dedup_store = MagicMock()
    adapter._platform_degrade_allows = MagicMock(side_effect=RuntimeError("controller broke"))
    cancel = _intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id="s1:1", idempotency_key="k-cancel")

    with pytest.raises(RuntimeError, match="controller broke"):
        await adapter.execute_with_outcome(_cmd(cancel, cmd_id=2))

    adapter._dedup_store.check_or_reserve_protected.assert_not_called()
    adapter._dedup_store.commit.assert_not_called()


@pytest.mark.asyncio
async def test_execute_new_unexpected_error_commits_dedup_slot_as_internal_error(adapter):
    adapter._dedup_store = MagicMock()
    adapter._dedup_store.check_or_reserve_protected.return_value = None
    adapter._platform_degrade_allows = MagicMock(side_effect=RuntimeError("controller broke"))
    new = _intent(idempotency_key="k-new")

    with pytest.raises(RuntimeError, match="controller broke"):
        await adapter.execute_with_outcome(_cmd(new))

    adapter._dedup_store.commit.assert_called_once_with("k-new", False, "internal_error", 0)


@pytest.mark.asyncio
async def test_add_to_dlq_commits_gateway_dedup_only_while_running(adapter):
    adapter._gateway_dedup = MagicMock()
    intent = _intent(idempotency_key="k-1")

    adapter.running = False
    await adapter._add_to_dlq(intent, RejectionReason.RATE_LIMIT, "limit")
    adapter._gateway_dedup.commit.assert_not_called()

    adapter.running = True
    await adapter._add_to_dlq(intent, RejectionReason.RATE_LIMIT, "limit")
    adapter._gateway_dedup.commit.assert_called_once_with("k-1", False, "limit", 0)


def test_resolve_not_sent_new_with_key_releases_exposure_by_command(adapter):
    adapter._gateway_exposure = MagicMock()
    adapter._gateway_dedup = MagicMock()
    cmd = _cmd(_intent(idempotency_key="k-1"))

    adapter._resolve_not_sent(cmd, "queue_full")

    adapter._gateway_exposure.release_by_command.assert_called_once_with("k-1", cmd)
    adapter._gateway_exposure.release_exposure.assert_not_called()
    adapter._gateway_dedup.commit.assert_called_once_with("k-1", False, "queue_full", 0)


def test_resolve_not_sent_new_without_key_releases_exposure_by_intent(adapter):
    adapter._gateway_exposure = MagicMock()
    intent = _intent(idempotency_key="")
    cmd = _cmd(intent)

    adapter._resolve_not_sent(cmd, "queue_full")

    adapter._gateway_exposure.release_by_command.assert_not_called()
    adapter._gateway_exposure.release_exposure.assert_called_once_with(
        ExposureKey.from_intent(intent, account="default"), intent, order_key=""
    )


def test_resolve_not_sent_cancel_never_releases_exposure(adapter):
    adapter._gateway_exposure = MagicMock()
    adapter._dedup_store = MagicMock()
    cancel = _intent(intent_type=IntentType.CANCEL, target_order_id="s1:1", idempotency_key="k-c")

    adapter._resolve_not_sent(_cmd(cancel), "queue_full")

    adapter._dedup_store.release.assert_called_once_with("k-c")
    assert adapter._gateway_exposure.mock_calls == []


def test_evict_lower_priority_skips_queue_items_without_an_intent(adapter):
    new_cmd = _cmd(_intent(intent_id=5, intent_type=IntentType.NEW), cmd_id=5)
    marker = SimpleNamespace(note="not a command")
    adapter._api_queue.put_nowait(marker)
    adapter._api_queue.put_nowait(new_cmd)

    victim = adapter._evict_lower_priority_for_safety_intent(IntentType.CANCEL)

    assert victim is new_cmd
    assert list(adapter._api_queue._queue) == [marker]


def test_evict_lower_priority_new_cannot_evict_anything(adapter):
    adapter._api_queue.put_nowait(_cmd(_intent(intent_id=5), cmd_id=5))

    assert adapter._evict_lower_priority_for_safety_intent(IntentType.NEW) is None
    assert adapter._api_queue.qsize() == 1


def test_record_queue_latency_without_recorder_is_a_noop(adapter):
    adapter.latency = None

    assert adapter._record_queue_latency(_cmd(_intent(), created_ns=1)) is None


def test_record_queue_latency_skips_command_without_creation_stamp(adapter):
    adapter.latency = MagicMock()

    adapter._record_queue_latency(_cmd(_intent(), created_ns=0))

    adapter.latency.record.assert_not_called()


def test_record_queue_latency_records_queue_wait_for_stamped_command(adapter):
    adapter.latency = MagicMock()

    adapter._record_queue_latency(_cmd(_intent(strategy_id="r47", trace_id="t-9"), created_ns=1))

    adapter.latency.record.assert_called_once()
    args = adapter.latency.record.call_args
    assert args.args[0] == "order_queue"
    assert args.args[1] > 0
    assert args.kwargs["strategy_id"] == "r47"
    assert args.kwargs["trace_id"] == "t-9"
