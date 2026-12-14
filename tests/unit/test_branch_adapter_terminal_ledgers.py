"""Branch tests for OrderAdapter's terminal/fill ledgers and terminal-state handling.

These ledgers stop a slot being released twice (fill then sweep then cancel
reject). Expiry, capacity and ordering corner cases must not resurrect an entry.
"""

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


from hft_platform.order.adapter import _PENDING_SENTINEL


def test_record_recent_terminal_at_zero_capacity_keeps_order_finished_but_not_recent(adapter):
    adapter._recently_terminal_max = 0

    adapter._record_recent_terminal("s1:1", reason="terminal")

    assert adapter._recently_terminal_orders == {}
    assert adapter._is_recently_terminal("s1:1") is False
    assert adapter.order_finished("s1:1") is True


def test_is_recently_terminal_true_within_ttl_and_false_after_expiry(adapter):
    now = time.monotonic()
    adapter._recently_terminal_orders["fresh"] = (now, "terminal")
    adapter._recently_terminal_orders["old"] = (now - 10_000.0, "terminal")

    assert adapter._is_recently_terminal("fresh") is True
    assert adapter._is_recently_terminal("old") is False
    assert "old" not in adapter._recently_terminal_orders
    assert adapter._is_recently_terminal("never_seen") is False


def test_filled_qty_for_expired_entry_reads_zero_and_is_dropped(adapter):
    now = time.monotonic()
    adapter._fill_ledger["fresh"] = (now, 5)
    adapter._fill_ledger["old"] = (now - 10_000.0, 7)

    assert adapter.filled_qty_for("fresh") == 5
    assert adapter.filled_qty_for("old") == 0
    assert "old" not in adapter._fill_ledger
    assert adapter.filled_qty_for("never_seen") == 0


def test_record_fill_ledger_restarts_cumulative_quantity_after_expiry(adapter):
    adapter._fill_ledger["s1:1"] = (time.monotonic() - 10_000.0, 7)

    cumulative = adapter._record_fill_ledger("s1:1", 2)

    assert cumulative == 2
    assert adapter.filled_qty_for("s1:1") == 2


def test_order_finished_true_within_ttl_and_false_after_expiry(adapter):
    now = time.monotonic()
    adapter._finished_orders["fresh"] = now
    adapter._finished_orders["old"] = now - 10_000.0

    assert adapter.order_finished("fresh") is True
    assert adapter.order_finished("old") is False
    assert "old" not in adapter._finished_orders
    assert adapter.order_finished("never_seen") is False


@pytest.mark.asyncio
async def test_on_order_fill_returns_false_when_order_no_longer_live(adapter):
    key = "s1:1"
    adapter._live_order_intents[key] = (_intent(qty=2), Side.BUY)

    completed = await adapter.on_order_fill(key, 2)

    assert completed is False
    assert adapter.filled_qty_for(key) == 2
    assert key in adapter._live_order_intents
    assert adapter.order_finished(key) is False


@pytest.mark.asyncio
async def test_on_order_fill_partial_fill_keeps_order_live(adapter):
    key = "s1:1"
    adapter.live_orders[key] = {"seq_no": "S1"}
    adapter._live_order_intents[key] = (_intent(qty=3), Side.BUY)

    completed = await adapter.on_order_fill(key, 1)

    assert completed is False
    assert key in adapter.live_orders


@pytest.mark.asyncio
async def test_on_order_fill_completing_fill_finishes_order_once(adapter):
    key = "s1:1"
    adapter.live_orders[key] = {"seq_no": "S1"}
    adapter._live_order_intents[key] = (_intent(qty=2), Side.BUY)

    first = await adapter.on_order_fill(key, 1)
    second = await adapter.on_order_fill(key, 1)
    third = await adapter.on_order_fill(key, 1)

    assert (first, second, third) == (False, True, False)
    assert key not in adapter.live_orders
    assert adapter.order_finished(key) is True


@pytest.mark.asyncio
async def test_on_terminal_state_notifies_explanation_assembler_for_registered_order(adapter):
    key = "s1:1"
    adapter.live_orders[key] = {"seq_no": "S1"}
    assembler = MagicMock()
    adapter.set_explanation_assembler(assembler)

    await adapter.on_terminal_state("s1", "1")

    assert key not in adapter.live_orders
    assembler.on_terminal.assert_called_once()
    kwargs = assembler.on_terminal.call_args.kwargs
    assert kwargs["client_order_id"] == key
    assert kwargs["ts_emit_ns"] > 0


@pytest.mark.asyncio
async def test_on_terminal_state_assembler_failure_does_not_keep_order_live(adapter):
    key = "s1:1"
    adapter.live_orders[key] = {"seq_no": "S1"}
    assembler = MagicMock()
    assembler.on_terminal.side_effect = RuntimeError("assembler down")
    adapter.set_explanation_assembler(assembler)

    await adapter.on_terminal_state("s1", "1")

    assert key not in adapter.live_orders
    assert adapter._is_recently_terminal(key) is True


@pytest.mark.asyncio
async def test_on_terminal_state_clears_placeholder_when_nothing_is_pending_for_strategy(adapter):
    key = "s1:1"
    adapter.live_orders[key] = _PENDING_SENTINEL
    adapter._live_order_intents[key] = (_intent(), Side.BUY)

    await adapter.on_terminal_state("s1", "1")

    assert key not in adapter.live_orders
    assert key not in adapter._live_order_intents
    assert adapter._is_recently_terminal(key) is True


@pytest.mark.asyncio
async def test_on_terminal_state_defers_when_strategy_has_order_in_flight(adapter):
    key = "s1:1"
    adapter.live_orders[key] = _PENDING_SENTINEL
    adapter._pending_order_keys.add(key)

    await adapter.on_terminal_state("s1", "1")

    assert adapter.live_orders[key] is _PENDING_SENTINEL
    assert [(sid, oid) for sid, oid, _ts in adapter._deferred_terminals] == [("s1", "1")]


def test_peek_strategy_from_pending_candidates_skips_empty_symbols_and_keeps_entry(adapter):
    adapter._pending_fill_index = {"TMFL6:BUY": ["s1:1"]}
    adapter._pending_fill_registered_at = {"s1:1": time.monotonic()}

    resolved = adapter.peek_strategy_from_pending_candidates(["", "TMFL6"], "Buy")

    assert resolved == "s1"
    assert adapter._pending_fill_index == {"TMFL6:BUY": ["s1:1"]}


def test_peek_strategy_from_pending_candidates_none_when_only_empty_symbols(adapter):
    adapter._pending_fill_index = {"TMFL6:BUY": ["s1:1"]}
    adapter._pending_fill_registered_at = {"s1:1": time.monotonic()}

    assert adapter.peek_strategy_from_pending_candidates(["", ""], "Buy") is None


def test_peek_order_key_from_pending_candidates_skips_empty_symbols_and_keeps_entry(adapter):
    adapter._pending_fill_index = {"TMFL6:SELL": ["s1:4"]}
    adapter._pending_fill_registered_at = {"s1:4": time.monotonic()}

    resolved = adapter.peek_order_key_from_pending_candidates(["", "TMFL6"], "Sell")

    assert resolved == "s1:4"
    assert adapter._pending_fill_index == {"TMFL6:SELL": ["s1:4"]}


def test_peek_order_key_from_pending_candidates_none_when_nothing_pending(adapter):
    assert adapter.peek_order_key_from_pending_candidates(["", "TMFL6"], "Sell") is None
