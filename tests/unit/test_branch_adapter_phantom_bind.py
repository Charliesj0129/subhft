"""Branch tests for phantom binding, fill claims and unsent-phantom release (order/adapter.py)."""

from __future__ import annotations

import asyncio
import time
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
from hft_platform.order import adapter as adapter_mod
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


from hft_platform.order.adapter import _PENDING_SENTINEL, _PhantomClaim


def _skeleton() -> OrderAdapter:
    return OrderAdapter.__new__(OrderAdapter)


def _fill(symbol: str = "TMFL6", side: Side = Side.BUY, qty: int = 1, order_id: str = "B1") -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, side=side, qty=qty, order_id=order_id, match_ts_ns=0)


class _SleepProbe:
    def __init__(self) -> None:
        self.calls: list[float] = []
        self.on_call: Any = None


@pytest.fixture
def sleep_probe(monkeypatch):
    probe = _SleepProbe()
    real_sleep = asyncio.sleep

    async def _sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        probe.calls.append(delay)
        if probe.on_call is not None:
            probe.on_call(len(probe.calls))
        await real_sleep(0)

    monkeypatch.setattr(adapter_mod.asyncio, "sleep", _sleep)
    return probe


def _register_phantom(adapter: OrderAdapter, intent: OrderIntent) -> str:
    with adapter._phantom_lock:
        return adapter._register_phantom(intent)


def test_has_unbound_phantom_only_for_the_same_strategy_and_symbol(adapter):
    _register_phantom(adapter, _intent(strategy_id="s1", symbol="TMFL6"))

    assert adapter._has_unbound_phantom("s1", "TMFL6") is True
    assert adapter._has_unbound_phantom("s2", "TMFL6") is False
    assert adapter._has_unbound_phantom("s1", "2330") is False


def test_forget_claim_remembers_key_and_bounds_forgotten_ledger(adapter, monkeypatch):
    monkeypatch.setattr(adapter_mod, "_FORGOTTEN_CLAIM_MAX", 2)
    claim = _PhantomClaim(ordno="B1", qty=1, fill_ts_ns=0, claimed_at=1.0)

    for idx in (1, 2, 3):
        adapter._forget_claim(f"s1:{idx}", claim, reason="evicted")

    assert list(adapter._get_forgotten_claims()) == ["s1:2", "s1:3"]
    adapter.metrics.phantom_claim_total.labels.assert_called_with(outcome="unverified")


@pytest.mark.asyncio
async def test_release_unsent_phantom_claimed_record_releases_nothing(adapter):
    intent = _intent(intent_id=4)
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    adapter._spawn_dlq_add = MagicMock()
    key = _register_phantom(adapter, intent)
    with adapter._phantom_lock:
        adapter._get_phantom_records()[key] = [
            rec._replace(claim=_PhantomClaim(ordno="B1", qty=1, fill_ts_ns=0, claimed_at=1.0))
            for rec in adapter._get_phantom_records()[key]
        ]

    adapter._release_unsent_phantom(intent)

    assert sink.empty()
    adapter._spawn_dlq_add.assert_not_called()
    adapter.metrics.order_reject_total.inc.assert_not_called()
    adapter.metrics.phantom_claim_total.labels.assert_called_with(outcome="misattributed")
    assert adapter.get_phantom_candidates() == frozenset()


@pytest.mark.asyncio
async def test_release_unsent_phantom_unclaimed_record_returns_slot_and_dead_letters(adapter):
    intent = _intent(intent_id=5)
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    adapter._spawn_dlq_add = MagicMock()
    _register_phantom(adapter, intent)

    adapter._release_unsent_phantom(intent)

    assert sink.get_nowait().reason_code == "place_order_not_sent"
    assert adapter.order_finished("s1:5") is True
    adapter._spawn_dlq_add.assert_called_once()
    adapter.metrics.order_reject_total.inc.assert_called_once_with()


def test_settle_claim_confirmed_without_fill_ledger_still_returns_verdict():
    adapter = _skeleton()
    claim = _PhantomClaim(ordno="B2", qty=3, fill_ts_ns=0, claimed_at=1.0)

    verdict = adapter._settle_claim("s1:1", claim, {"ord_no": "B2"}, False)

    assert verdict == "confirmed"
    assert getattr(adapter, "_fill_ledger", None) is None


def test_settle_claim_confirmed_records_claimed_quantity_in_fill_ledger(adapter):
    claim = _PhantomClaim(ordno="B2", qty=3, fill_ts_ns=0, claimed_at=1.0)

    verdict = adapter._settle_claim("s1:1", claim, {"ord_no": "B2"}, False)

    assert verdict == "confirmed"
    assert adapter.filled_qty_for("s1:1") == 3


def test_settle_claim_misattributed_marks_order_finished_without_ledger_entry(adapter):
    claim = _PhantomClaim(ordno="B2", qty=3, fill_ts_ns=0, claimed_at=1.0)

    verdict = adapter._settle_claim("s1:1", claim, {"ord_no": "OTHER"}, False)

    assert verdict == "misattributed"
    assert adapter.filled_qty_for("s1:1") == 0
    assert adapter.order_finished("s1:1") is True


def test_note_phantom_fill_without_ledger_is_a_noop():
    adapter = _skeleton()

    assert adapter._note_phantom_fill("s1:1", _fill(qty=2)) is None
    assert getattr(adapter, "_fill_ledger", None) is None


def test_note_phantom_fill_adds_fill_quantity_to_ledger(adapter):
    adapter._note_phantom_fill("s1:1", _fill(qty=2))
    adapter._note_phantom_fill("s1:1", _fill(qty=1))

    assert adapter.filled_qty_for("s1:1") == 3


def test_resolve_phantom_fill_keeps_index_key_while_other_orders_still_pending(adapter):
    _register_phantom(adapter, _intent(intent_id=1))
    adapter._pending_fill_index = {"TMFL6:BUY": ["s1:1", "s1:2"]}
    adapter._pending_fill_registered_at = {"s1:1": time.monotonic(), "s1:2": time.monotonic()}

    resolved = adapter.resolve_phantom_fill(_fill())

    assert resolved == "s1"
    assert adapter._pending_fill_index == {"TMFL6:BUY": ["s1:2"]}
    assert "s1:1" not in adapter._pending_fill_registered_at
    claim = adapter._get_phantom_records()["s1:1"][0].claim
    assert claim is not None
    assert claim.ordno == "B1"
    adapter.metrics.phantom_claim_total.labels.assert_called_with(outcome="tentative")


def test_resolve_phantom_fill_known_order_without_phantom_record_lands_in_fill_ledger(adapter):
    _register_phantom(adapter, _intent(strategy_id="s9", intent_id=9, symbol="2330"))
    adapter._pending_fill_index = {"TMFL6:SELL": ["s1:7"]}
    adapter._pending_fill_registered_at = {"s1:7": time.monotonic()}

    resolved = adapter.resolve_phantom_fill(_fill(side=Side.SELL, qty=2))

    assert resolved == "s1"
    assert adapter._pending_fill_index == {}
    assert adapter.filled_qty_for("s1:7") == 2
    assert adapter.get_phantom_candidates() == frozenset({"s9:9"})


@pytest.mark.asyncio
async def test_bind_late_trade_waits_for_placeholder_to_clear_then_cancels(adapter, sleep_probe):
    intent = _intent(intent_id=1)
    key = "s1:1"
    trade = {"seq_no": "S1", "ord_no": "B1"}
    adapter.live_orders[key] = _PENDING_SENTINEL
    _register_phantom(adapter, intent)
    adapter._cancel_bound_trade = AsyncMock(return_value="cancel_sent")
    sleep_probe.on_call = lambda n: adapter.live_orders.pop(key, None) if n == 3 else None

    await adapter._bind_late_trade(intent, trade)

    assert len(sleep_probe.calls) == 3
    assert adapter.live_orders[key] is trade
    assert adapter.order_id_map["S1"] == key
    assert adapter.order_id_map["B1"] == key
    assert adapter._live_order_intents[key] == (intent, Side.BUY)
    adapter._cancel_bound_trade.assert_awaited_once_with(key, intent, trade)
    adapter.metrics.phantom_bound_total.labels.assert_called_with(outcome="cancel_sent")


@pytest.mark.asyncio
async def test_bind_late_trade_stops_waiting_after_fifty_polls_of_a_stuck_placeholder(adapter, sleep_probe):
    intent = _intent(intent_id=2)
    key = "s1:2"
    trade = {"seq_no": "S2"}
    adapter.live_orders[key] = _PENDING_SENTINEL
    _register_phantom(adapter, intent)
    adapter._cancel_bound_trade = AsyncMock(return_value="cancel_sent")

    await adapter._bind_late_trade(intent, trade)

    assert len(sleep_probe.calls) == 50
    assert adapter.live_orders[key] is trade
    adapter._cancel_bound_trade.assert_awaited_once_with(key, intent, trade)


@pytest.mark.asyncio
async def test_bind_late_trade_without_broker_ids_keeps_phantom_for_ttl(adapter):
    intent = _intent(intent_id=3)
    key = _register_phantom(adapter, intent)
    adapter._cancel_bound_trade = AsyncMock(return_value="cancel_sent")

    await adapter._bind_late_trade(intent, {"status": {}})

    adapter._cancel_bound_trade.assert_not_awaited()
    assert key not in adapter.live_orders
    assert adapter.get_phantom_candidates() == frozenset({key})
    adapter.metrics.phantom_bound_total.labels.assert_called_with(outcome="kept_for_ttl")


@pytest.mark.asyncio
async def test_bind_late_trade_skips_cancel_when_terminal_beat_the_registration(adapter):
    intent = _intent(intent_id=4)
    key = "s1:4"
    trade = {"seq_no": "S4"}
    _register_phantom(adapter, intent)
    adapter._cancel_bound_trade = AsyncMock(return_value="cancel_sent")

    async def _terminal_arrives(order_key: str, bound_trade: Any) -> None:
        adapter.live_orders.pop(order_key, None)

    adapter._drain_deferred_terminals = _terminal_arrives

    await adapter._bind_late_trade(intent, trade)

    adapter._cancel_bound_trade.assert_not_awaited()
    adapter.metrics.phantom_bound_total.labels.assert_called_with(outcome="skipped_gone")


@pytest.mark.asyncio
async def test_bind_late_trade_does_not_send_second_cancel_when_one_is_in_flight(adapter):
    intent = _intent(intent_id=5)
    key = "s1:5"
    trade = {"seq_no": "S5"}
    _register_phantom(adapter, intent)
    adapter._cancel_bound_trade = AsyncMock(return_value="cancel_sent")
    adapter._mark_cancel_inflight(key)

    await adapter._bind_late_trade(intent, trade)

    adapter._cancel_bound_trade.assert_not_awaited()
    assert adapter.live_orders[key] is trade
    adapter.metrics.phantom_bound_total.labels.assert_called_with(outcome="cancel_inflight")
