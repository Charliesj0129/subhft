"""Reduce-only: which sent orders still count against a position, and for how long."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.execution import OrderStatus
from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side
from hft_platform.execution.router import ExecutionRouter
from hft_platform.order import adapter as adapter_module
from hft_platform.order.adapter import OrderAdapter

SYMBOL = "TMFR1"
TTL = 900.0
LIVE_TTL = 300.0


@pytest.fixture
def clock(monkeypatch):
    now = {"s": 100_000.0}
    monkeypatch.setattr(adapter_module.time, "monotonic", lambda: now["s"])
    return now


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    config = tmp_path / "order.yaml"
    config.write_text("circuit_breaker:\n  threshold: 5\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    with patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange.return_value = "TAIFEX"
        built = OrderAdapter(str(config), asyncio.Queue(), client)
        built.position_store = SimpleNamespace(
            positions={"a": SimpleNamespace(symbol=SYMBOL, net_qty=5, strategy_id="S")}
        )
        built._fill_ledger_ttl_s = TTL
        built._live_orders_ttl_s = LIVE_TTL
        yield built


def _intent(qty: int = 1, side: Side = Side.SELL, symbol: str = SYMBOL, **fields) -> OrderIntent:
    return OrderIntent(1, "S", symbol, IntentType.NEW, side, 100, qty, **fields)


def closable(adapter: OrderAdapter) -> int:
    """How many of the five long lots another SELL may still close."""
    return max((q for q in range(1, 8) if adapter._platform_reduce_only_new_order_allowed(_intent(q))), default=0)


def _sent(adapter: OrderAdapter, key: str, qty: int, side: Side = Side.SELL, symbol: str = SYMBOL) -> None:
    adapter._track_live_order_intent(key, _intent(qty, side, symbol), side)


def _phantom(adapter: OrderAdapter, qty: int, side: int, symbol: str = SYMBOL, claimed: int = 0) -> None:
    claim = adapter_module._PhantomClaim("o1", claimed, 0, 0.0) if claimed else None
    entry = adapter_module._PhantomEntry(0.0, symbol, 0, _intent(qty, symbol=symbol), side, claim)
    adapter._get_phantom_records().setdefault(f"S:{len(adapter._get_phantom_records())}", []).append(entry)


def _unproven(
    adapter: OrderAdapter, key: str, qty: int, since: float, side: Side = Side.SELL, symbol=SYMBOL, trade=None
):
    order = adapter_module._UnprovenOrder(_intent(qty, side, symbol), side, trade, since)
    adapter._get_unproven_orders()[key] = order


@pytest.mark.parametrize(
    ("side", "symbol", "counted"),
    [(int(Side.SELL), SYMBOL, 2), (-1, SYMBOL, 2), (int(Side.BUY), SYMBOL, 0), (int(Side.SELL), "OTHER", 0)],
)
def test_a_timed_out_order_holds_its_lots_on_its_own_symbol_and_side(adapter, side, symbol, counted) -> None:
    _phantom(adapter, 2, side, symbol)
    assert closable(adapter) == 5 - counted


def test_a_timed_out_order_of_unknown_side_holds_back_a_buy_too(adapter) -> None:
    _phantom(adapter, 2, -1)
    assert adapter._pending_close_qty(SYMBOL, Side.BUY) == 2


def test_lots_claimed_for_a_timed_out_order_are_not_counted_twice(adapter) -> None:
    _phantom(adapter, 3, int(Side.SELL), claimed=1)
    assert closable(adapter) == 3
    adapter._get_phantom_records().clear()
    _phantom(adapter, 3, int(Side.SELL), claimed=3)
    assert closable(adapter) == 5


@pytest.mark.parametrize(("quantity", "filled", "counted"), [(3, 0, 3), (3, 1, 2), (3, 3, 0)])
def test_a_trade_without_an_intent_counts_what_has_not_filled(adapter, quantity, filled, counted) -> None:
    adapter.live_orders["S:9"] = {"contract": {"code": SYMBOL}, "order": {"action": "Sell", "quantity": quantity}}
    adapter._record_fill_ledger("S:9", filled)
    assert closable(adapter) == 5 - counted


def test_a_filled_order_still_listed_as_live_holds_nothing(adapter) -> None:
    _sent(adapter, "S:1", 2)
    adapter.live_orders["S:1"] = object()
    adapter._record_fill_ledger("S:1", 2)
    assert closable(adapter) == 5


@pytest.mark.parametrize(("filled", "counted"), [(0, 3), (2, 1), (3, 0)])
def test_an_order_cleared_at_reconnect_holds_its_unfilled_lots(adapter, clock, filled, counted) -> None:
    _unproven(adapter, "S:1", 3, clock["s"])
    adapter._record_fill_ledger("S:1", filled)
    assert closable(adapter) == 5 - counted
    assert bool(adapter._drop_ended_unproven()) is (counted > 0)


@pytest.mark.parametrize(("side", "symbol"), [(Side.BUY, SYMBOL), (Side.SELL, "OTHER")])
def test_an_unproven_order_elsewhere_holds_nothing_here(adapter, clock, side, symbol) -> None:
    _unproven(adapter, "S:1", 3, clock["s"], side, symbol)
    assert closable(adapter) == 5


def test_an_unproven_order_is_held_to_the_end_of_the_live_order_ttl(adapter, clock) -> None:
    _unproven(adapter, "S:1", 3, clock["s"])
    clock["s"] += LIVE_TTL
    assert closable(adapter) == 2
    clock["s"] += 1
    assert closable(adapter) == 5


@pytest.mark.parametrize("dropped_after_asking", [0.0, -1.0])
def test_an_order_the_broker_no_longer_lists_is_held_only_for_the_deal_grace(
    adapter, clock, dropped_after_asking
) -> None:
    trade = {"order": {"ordno": "o1", "seqno": "s1", "id": "i1"}}
    asked_at = clock["s"]
    _unproven(adapter, "S:1", 3, asked_at + dropped_after_asking, trade=trade)
    assert adapter._is_broker_trade(trade)
    adapter._settle_unproven_orders([], asked_at)
    grace_s = adapter_module._UNKNOWN_TERMINAL_GRACE_NS / 1_000_000_000
    clock["s"] += grace_s - 0.5
    assert closable(adapter) == 2
    clock["s"] += 1
    assert closable(adapter) == 5


def _ended(adapter: OrderAdapter, key: str, reported: int, qty: int = 2) -> None:
    _sent(adapter, key, qty)
    adapter.expect_fills(key, reported)


def test_fills_reported_but_not_arrived_stay_counted_until_the_ttl(adapter, clock) -> None:
    _ended(adapter, "S:1", 2)
    clock["s"] += TTL
    _ended(adapter, "S:2", 1)
    assert closable(adapter) == 2
    clock["s"] += 1
    assert closable(adapter) == 4


def test_an_order_whose_deals_arrived_stays_uncounted_after_its_ledger_ages_out(adapter, clock) -> None:
    _sent(adapter, "S:1", 2)
    adapter._record_fill_ledger("S:1", 2)
    clock["s"] += 100
    adapter.expect_fills("S:1", 2)
    clock["s"] += TTL - 50
    assert closable(adapter) == 5


def test_an_order_whose_deals_arrived_stays_uncounted_when_the_ledger_drops_it(adapter, clock) -> None:
    _ended(adapter, "S:1", 2)
    adapter._record_fill_ledger("S:1", 2)
    assert closable(adapter) == 5
    adapter._fill_ledger_max = 1
    adapter._record_fill_ledger("S:2", 1)
    assert closable(adapter) == 5


def test_a_terminal_report_for_an_unknown_order_is_ignored(adapter, clock) -> None:
    adapter.expect_fills("S:404", 2)
    assert closable(adapter) == 5


def test_more_deals_than_reported_do_not_free_another_orders_lots(adapter, clock) -> None:
    _ended(adapter, "S:1", 1)
    adapter._record_fill_ledger("S:1", 2)
    _ended(adapter, "S:2", 2)
    assert closable(adapter) == 3


def test_fills_due_count_once_and_only_on_their_own_symbol_and_side(adapter, clock) -> None:
    _ended(adapter, "S:1", 2)
    adapter.live_orders["S:1"] = object()
    assert closable(adapter) == 3
    del adapter.live_orders["S:1"]
    _sent(adapter, "S:2", 1, Side.BUY)
    adapter.expect_fills("S:2", 1)
    _sent(adapter, "S:3", 1, Side.SELL, "OTHER")
    adapter.expect_fills("S:3", 1)
    assert closable(adapter) == 3


def test_a_fill_is_remembered_to_the_end_of_the_ledger_ttl(adapter, clock) -> None:
    adapter._record_fill_ledger("S:1", 1)
    clock["s"] += TTL
    adapter._record_fill_ledger("S:2", 1)
    assert adapter.filled_qty_for("S:1") == 1
    clock["s"] += 1
    assert adapter.filled_qty_for("S:1") == 0


def test_a_full_ledger_drops_the_order_that_traded_longest_ago(adapter, clock) -> None:
    adapter._fill_ledger_max = 2
    for key in ("S:1", "S:2", "S:1", "S:3"):
        adapter._record_fill_ledger(key, 1)
    assert [adapter.filled_qty_for(key) for key in ("S:1", "S:2", "S:3")] == [2, 0, 1]


def test_an_early_fill_reaches_its_order_within_the_live_order_ttl(adapter, clock) -> None:
    adapter.note_unmatched_fill("o1", 1)
    clock["s"] += LIVE_TTL
    adapter.note_unmatched_fill("o2", 1)
    adapter._credit_early_fills("S:1", ["o1"])
    assert adapter.filled_qty_for("S:1") == 1


@pytest.mark.parametrize(("order_number", "qty"), [("o2", 0), ("", 1)])
def test_a_fill_that_cannot_be_matched_does_not_push_out_a_held_one(adapter, clock, order_number, qty) -> None:
    adapter._cancel_inflight_max = 1
    adapter.note_unmatched_fill("o1", 1)
    adapter.note_unmatched_fill(order_number, qty)
    adapter._credit_early_fills("S:1", ["o1"])
    assert adapter.filled_qty_for("S:1") == 1


def test_an_order_with_no_early_fill_takes_no_room_in_the_ledger(adapter, clock) -> None:
    adapter._fill_ledger_max = 1
    adapter._record_fill_ledger("S:1", 1)
    adapter.note_unmatched_fill("o9", 1)
    adapter._credit_early_fills("S:2", ["other"])
    assert adapter.filled_qty_for("S:1") == 1


def test_a_completed_order_leaves_no_per_order_state(adapter) -> None:
    async def run() -> bool:
        _sent(adapter, "S:1", 1)
        adapter.live_orders["S:1"] = object()
        adapter._cmd_created_ns_map["S:1"] = 1
        adapter._cmd_tca_map["S:1"] = (1, 1)
        await adapter._register_pending_fill("S:1", SYMBOL, Side.SELL, "token")
        return await adapter.on_order_fill("S:1", 1)

    assert asyncio.run(run()) is True
    assert "S:1" not in adapter._cmd_created_ns_map
    assert "S:1" not in adapter._cmd_tca_map
    assert not any("S:1" in keys for keys in adapter._pending_fill_index.values())


@pytest.mark.parametrize("entry", ["note_unmatched_fill", "on_order_fill"])
def test_fill_ledgers_are_refused_off_the_engine_thread(adapter, entry) -> None:
    adapter._assert_engine_thread()
    raised: list[BaseException] = []

    def call() -> None:
        try:
            if entry == "note_unmatched_fill":
                adapter.note_unmatched_fill("o1", 1)
            else:
                asyncio.run(adapter.on_order_fill("S:1", 1))
        except Exception as exc:  # noqa: BLE001
            raised.append(exc)

    thread = threading.Thread(target=call)
    thread.start()
    thread.join()
    assert len(raised) == 1
    assert adapter.filled_qty_for("S:1") == 0
    assert not adapter._early_fills


def test_reduce_only_entered_at_dispatch_frees_the_key_and_the_gateway_reservation(adapter) -> None:
    adapter._broker_codec = MagicMock()
    adapter._metadata = SimpleNamespace(price_scale=lambda _symbol: 10_000)
    adapter.price_codec = SimpleNamespace(descale=lambda _symbol, price: price / 10_000)
    adapter._call_api = AsyncMock(return_value={"seq_no": "S1"})
    adapter._dedup_store = MagicMock()
    adapter._gateway_dedup = MagicMock()
    adapter.platform_degrade_controller = SimpleNamespace(
        reduce_only_active=True,
        allow_intent=lambda **_fields: False,
        reference_net_qty_after_fills=lambda _symbol, _net: None,
    )
    cmd = OrderCommand(7, _intent(side=Side.BUY, idempotency_key="k"), 2**62, 0)
    with patch.object(OrderAdapter, "_reject_before_dispatch", AsyncMock()):
        assert asyncio.run(adapter._dispatch_to_api(cmd)) is False
    adapter._call_api.assert_not_awaited()
    adapter._dedup_store.release.assert_called_once_with("k")
    adapter._gateway_dedup.commit.assert_called_once_with("k", False, "platform_reduce_only", 0)


def test_early_fills_beyond_the_cap_are_forgotten(adapter, clock) -> None:
    adapter._cancel_inflight_max = 0
    adapter.note_unmatched_fill("B1", 1)
    assert not adapter._early_fills


def test_an_expired_fill_expectation_is_dropped_when_another_order_ends(adapter, clock) -> None:
    _sent(adapter, "S:1", 1)
    adapter.expect_fills("S:1", 1)
    clock["s"] += TTL + 1
    _sent(adapter, "S:2", 2)
    adapter.expect_fills("S:2", 2)
    assert set(adapter._fills_due) == {"S:2"}


def test_an_early_fill_of_an_order_unknown_to_admission_changes_only_the_ledger(adapter, clock) -> None:
    adapter._admission = MagicMock()
    adapter._admission.cmd_id_for.return_value = None
    adapter.note_unmatched_fill("B1", 2)
    adapter._credit_early_fills("S:1", ["B1"])
    assert adapter.filled_qty_for("S:1") == 2
    adapter._admission.fill_applied.assert_not_called()


def test_a_timed_out_order_that_is_live_again_is_not_counted_twice(adapter) -> None:
    _phantom(adapter, 2, int(Side.SELL))
    assert adapter._phantom_qty(SYMBOL, Side.SELL) == 2
    adapter.live_orders["S:0"] = object()
    assert adapter._phantom_qty(SYMBOL, Side.SELL) == 0


def test_a_rejected_order_leaves_no_fill_expectation() -> None:
    tracker = MagicMock()
    router = ExecutionRouter.__new__(ExecutionRouter)
    router._fill_tracker = tracker
    order = SimpleNamespace(client_order_id="S:1", status=OrderStatus.FAILED, submitted_qty=2)
    router._note_fills_due(order, None)
    tracker.expect_fills.assert_not_called()
    order.status = OrderStatus.FILLED
    router._note_fills_due(order, None)
    tracker.expect_fills.assert_called_once_with("S:1", 2)
