"""Branch tests for OrderAdapter's optional StormGuard hooks (order/adapter.py).

StormGuard is injected after construction and an older or partial guard may
lack any hook. Every hook must degrade to the conservative answer instead of
raising into the order path.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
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


def test_set_storm_guard_without_stall_provider_hook_still_binds_guard(adapter):
    guard = SimpleNamespace()

    adapter.set_storm_guard(guard)

    assert adapter._storm_guard is guard


def test_set_storm_guard_hands_over_broker_silence_probe(adapter):
    guard = SimpleNamespace(set_broker_stall_provider=MagicMock())

    adapter.set_storm_guard(guard)

    guard.set_broker_stall_provider.assert_called_once_with(adapter.broker_silence_ns)


@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND])
def test_backpressure_blocks_false_when_guard_lacks_predicate(adapter, intent_type):
    adapter._storm_guard = SimpleNamespace()

    assert adapter._backpressure_blocks(_intent(intent_type=intent_type)) is False


def test_backpressure_blocks_only_on_literal_true(adapter):
    adapter._storm_guard = SimpleNamespace(backpressure_blocks=lambda intent: "yes")
    assert adapter._backpressure_blocks(_intent()) is False

    adapter._storm_guard = SimpleNamespace(backpressure_blocks=lambda intent: True)
    assert adapter._backpressure_blocks(_intent()) is True


def test_observe_order_rtt_ignores_guard_without_rtt_hook(adapter):
    adapter._storm_guard = SimpleNamespace()

    assert adapter._observe_order_rtt("place_order", 5_000_000) is None


def test_observe_order_rtt_reports_microseconds_to_guard(adapter):
    observe = MagicMock()
    adapter._storm_guard = SimpleNamespace(observe_order_rtt_us=observe)

    adapter._observe_order_rtt("place_order", 5_000_000)

    observe.assert_called_once_with(5_000)


def test_observe_order_rtt_skips_non_positive_duration(adapter):
    observe = MagicMock()
    adapter._storm_guard = SimpleNamespace(observe_order_rtt_us=observe)

    adapter._observe_order_rtt("place_order", 0)

    observe.assert_not_called()


def test_begin_dispatch_ticket_none_when_guard_lacks_begin_dispatch(adapter):
    adapter._storm_guard = SimpleNamespace()

    assert adapter._begin_dispatch_ticket(_intent()) is None


def test_begin_dispatch_ticket_none_when_guard_refuses_admission(adapter):
    adapter._storm_guard = SimpleNamespace(begin_dispatch=lambda intent: (False, "halt", 41))

    assert adapter._begin_dispatch_ticket(_intent()) is None


def test_begin_dispatch_ticket_returns_id_when_admitted(adapter):
    adapter._storm_guard = SimpleNamespace(begin_dispatch=lambda intent: (True, "", 41))

    assert adapter._begin_dispatch_ticket(_intent()) == 41


@pytest.mark.asyncio
async def test_end_dispatch_ticket_without_guard_issues_no_cancel(adapter):
    adapter._storm_guard = None

    await adapter._end_dispatch_ticket(7, _intent(), object(), cmd_id=1)

    adapter.client.cancel_order.assert_not_called()


@pytest.mark.asyncio
async def test_end_dispatch_ticket_guard_without_end_hook_issues_no_cancel(adapter):
    adapter._storm_guard = SimpleNamespace()

    await adapter._end_dispatch_ticket(7, _intent(), object(), cmd_id=1)

    adapter.client.cancel_order.assert_not_called()


@pytest.mark.asyncio
async def test_end_dispatch_ticket_halt_during_dispatch_cancels_the_trade(adapter):
    trade = {"seq_no": "S1"}
    adapter._storm_guard = SimpleNamespace(end_dispatch=lambda ticket: True)
    adapter._run_blocking_call = AsyncMock(return_value={})

    await adapter._end_dispatch_ticket(7, _intent(), trade, cmd_id=1)

    adapter._run_blocking_call.assert_awaited_once_with(adapter.client.cancel_order, trade, _track_broker=True)


@pytest.mark.asyncio
async def test_end_dispatch_ticket_halt_with_no_trade_does_not_cancel(adapter):
    adapter._storm_guard = SimpleNamespace(end_dispatch=lambda ticket: True)
    adapter._run_blocking_call = AsyncMock(return_value={})

    await adapter._end_dispatch_ticket(7, _intent(), None, cmd_id=1)

    adapter._run_blocking_call.assert_not_awaited()


def test_intent_reduces_position_false_when_guard_lacks_predicate(adapter):
    adapter._storm_guard = SimpleNamespace()

    assert adapter._intent_reduces_position(_intent(side=Side.SELL)) is False


def test_intent_reduces_position_false_when_guard_predicate_raises(adapter):
    def _boom(intent):
        raise RuntimeError("provider down")

    adapter._storm_guard = SimpleNamespace(_intent_reduces_position=_boom)

    assert adapter._intent_reduces_position(_intent(side=Side.SELL)) is False
