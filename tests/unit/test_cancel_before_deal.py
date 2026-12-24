"""A CANCELLED status that arrives before its deal must not retire the admission reservation early.

Shioaji futures order events carry no deal quantity, so the platform's own applied-deal ledger reads zero
until a deal lands. The router therefore reads the broker's final fill from the status block
(order_quantity - cancel_quantity); a status without a usable quantity holds the reservation UNKNOWN until the
deals fill it or the broker has been asked what it still works.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import hft_platform.order.adapter as adapter_module
from hft_platform.contracts.execution import PositionDelta
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.field_map import FubonExecFieldMap
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk import admission as adm

SYMBOL = "TMFK6"
STRATEGY = "S1"
ORDER_KEY = "S1:1"
BROKER_ID = "O1"
CMD_ID = 11


def _order_raw(
    status: str, order_quantity: int | None = None, cancel_quantity: int | None = None, op_code: str = "00"
) -> RawExecEvent:
    block: dict[str, Any] = {"status": status, "exchange_ts": 1_700_000_000}
    if order_quantity is not None:
        block["order_quantity"] = order_quantity
    if cancel_quantity is not None:
        block["cancel_quantity"] = cancel_quantity
    data = {
        "operation": {"op_type": "Cancel", "op_code": op_code, "op_msg": ""},
        "order": {"ordno": BROKER_ID, "seqno": "1", "id": "X1", "action": "Buy", "price": 20000.0, "quantity": 3},
        "status": block,
        "contract": {"full_code": SYMBOL},
    }
    return RawExecEvent(topic="order", data=data, ingest_ts_ns=10_000)


def _cancelled(order_quantity: int | None = None, cancel_quantity: int | None = None) -> RawExecEvent:
    return _order_raw("Cancelled", order_quantity, cancel_quantity)


def _deal(seq: str, qty: int = 1) -> RawExecEvent:
    data = {
        "seqno": seq,
        "ordno": BROKER_ID,
        "code": SYMBOL,
        "action": "Buy",
        "price": 20000.0,
        "quantity": qty,
        "account_id": "acct",
        "ts": 1_700_000_000.0,
    }
    return RawExecEvent(topic="deal", data=data, ingest_ts_ns=10_000)


def _delta() -> PositionDelta:
    return PositionDelta(
        account_id="acct",
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        net_qty=1,
        avg_price=200_000_000,
        realized_pnl=0,
        unrealized_pnl=0,
        delta_source="FILL",
    )


class _Book:
    """One admitted BUY of qty lots on S1:1, marked sent, with the records its ledger journalled."""

    def __init__(self, qty: int = 3) -> None:
        self.records: list[dict[str, Any]] = []
        self.shared = adm.SharedAdmission(
            account_provider=lambda: "acct",
            position_provider=lambda symbol, strategy: 0,
            limit_provider=lambda strategy: 5,
            reduce_only_provider=lambda strategy: False,
            journal=self.records.append,
        )
        intent = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, 10_000, qty, TIF.LIMIT)
        self.cmd = OrderCommand(cmd_id=CMD_ID, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.NORMAL)
        assert self.shared.admit(self.cmd) == (True, "OK")
        self.shared.mark_sent(CMD_ID)

    def pending(self) -> tuple[int, int]:
        return self.shared.pending_quantities(SYMBOL, STRATEGY)

    def count(self, op: str) -> int:
        return [record["op"] for record in self.records].count(op)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fill_dedup.jsonl"))
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))


@pytest.fixture
def book() -> _Book:
    return _Book()


def _router(book: _Book | None) -> tuple[ExecutionRouter, MagicMock]:
    store = MagicMock()
    store.positions = {}
    store.on_fill = MagicMock(return_value=_delta())

    store.applied = 0

    async def on_fill_async(fill: Any) -> PositionDelta:
        store.applied += 1
        return _delta()

    store.on_fill_async = on_fill_async
    risk = SimpleNamespace(admission=book.shared) if book is not None else None
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {BROKER_ID: ORDER_KEY}, store, MagicMock(), risk_engine=risk)
    router.normalizer._resolve_strategy_id = lambda raw: STRATEGY
    return router, store


async def _drive(router: ExecutionRouter, *raws: RawExecEvent) -> None:
    for raw in raws:
        router.raw_queue.put_nowait(raw)
    router.running = True
    task = asyncio.create_task(router._run_router_loop())
    await router.raw_queue.join()
    router.running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancel_before_a_partial_deal_holds_the_reservation_until_the_deal_applies(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2))
    assert book.shared.reserved(CMD_ID)
    assert book.pending() == (3, 0)
    assert book.count("terminal") == 0
    await _drive(router, _deal("D1", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 1


@pytest.mark.asyncio
async def test_cancel_after_the_partial_deal_retires_the_reservation_at_the_status(book):
    router, _ = _router(book)
    await _drive(router, _deal("D1", 1))
    assert book.pending() == (2, 0)
    assert book.shared.reserved(CMD_ID)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_cancel_reporting_no_cancelled_lot_waits_for_the_full_reserved_quantity(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=0))
    assert book.shared.reserved(CMD_ID)
    assert [cmd for cmd, _ in book.shared.unknown_terminals()] == [CMD_ID]
    await _drive(router, _deal("D1", 1), _deal("D2", 1))
    assert book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 0
    await _drive(router, _deal("D3", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_cancel_of_every_lot_with_zero_fills_retires_the_reservation_at_once(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=3))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 0


@pytest.mark.asyncio
async def test_rejected_status_retires_the_reservation_without_a_fill_count(book):
    router, _ = _router(book)
    await _drive(router, _order_raw("Failed"))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_cancel_without_cancel_quantity_stays_reserved_until_the_deals_fill_it(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3))
    assert book.shared.reserved(CMD_ID)
    assert book.pending() == (3, 0)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
    await _drive(router, _deal("D1", 2))
    assert book.shared.reserved(CMD_ID)
    await _drive(router, _deal("D2", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_cancel_without_any_quantity_block_stays_reserved(book):
    router, _ = _router(book)
    await _drive(router, _cancelled())
    assert book.shared.reserved(CMD_ID)
    assert book.pending() == (3, 0)
    assert book.count("terminal") == 0


@pytest.mark.asyncio
async def test_duplicate_cancel_after_a_known_target_keeps_the_reservation_for_the_deal(book):
    router, _ = _router(book)
    await _drive(
        router, _cancelled(order_quantity=3, cancel_quantity=2), _cancelled(order_quantity=3, cancel_quantity=2)
    )
    assert book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 0
    await _drive(router, _deal("D1", 1))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2))
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_reject_after_a_cancel_that_reported_fills_does_not_retire_before_the_deal(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2), _order_raw("Failed", op_code="99"))
    assert book.shared.reserved(CMD_ID)
    assert book.pending() == (3, 0)
    await _drive(router, _deal("D1", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_reject_after_a_cancel_without_a_fill_count_does_not_retire_the_unknown_hold(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3), _order_raw("Failed", op_code="99"))
    assert book.shared.reserved(CMD_ID)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
    assert book.count("terminal") == 0


@pytest.mark.asyncio
async def test_later_cancel_reporting_its_fills_resolves_an_unknown_hold(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3))
    assert book.shared.reserved(CMD_ID)
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=3))
    assert not book.shared.reserved(CMD_ID)
    assert book.shared.unknown_terminals() == []
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_later_cancel_reporting_a_partial_fill_replaces_an_unknown_hold_with_its_target(book):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3))
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2))
    assert book.shared.unknown_terminals() == []
    assert book.shared.terminal_held(CMD_ID)
    assert book.shared.reserved(CMD_ID)
    await _drive(router, _deal("D1", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_off_mode_cancel_never_consults_the_status_quantity_and_applies_the_deal():
    router, store = _router(None)
    reader = MagicMock()
    router.normalizer.terminal_filled_qty = reader
    assert router._admission is None
    await _drive(router, _cancelled(order_quantity=3), _deal("D1", 1))
    reader.assert_not_called()
    assert store.applied == 1


def _normalizer(field_map: Any = None) -> ExecutionNormalizer:
    with patch("hft_platform.execution.normalizer.MetricsRegistry") as registry:
        registry.get.return_value = MagicMock()
        return ExecutionNormalizer(field_map=field_map)


@pytest.mark.parametrize(
    ("order_quantity", "cancel_quantity", "expected"),
    [
        (3, 2, 1),
        (3, 3, 0),
        (3, 1, 2),
        ("3", "2", 1),
        (3, None, None),
        (None, 2, None),
        (3, 0, None),
        (3, 4, None),
        (True, 1, None),
        (3.0, 1, None),
        ("x", 1, None),
    ],
)
def test_terminal_filled_qty_reads_the_final_fill_from_the_status_block(order_quantity, cancel_quantity, expected):
    raw = _cancelled(order_quantity=order_quantity, cancel_quantity=cancel_quantity)
    assert _normalizer().terminal_filled_qty(raw) == expected


def test_terminal_filled_qty_reads_a_wrapped_payload_and_the_fubon_map():
    inner = _cancelled(order_quantity=5, cancel_quantity=2).data
    wrapped = RawExecEvent(topic="order", data={"payload": inner, "state": "Cancelled"}, ingest_ts_ns=1)
    assert _normalizer(FubonExecFieldMap()).terminal_filled_qty(wrapped) == 3


def test_terminal_filled_qty_is_unknown_for_a_payload_that_is_not_a_mapping():
    raw = RawExecEvent(topic="order", data={"payload": object()}, ingest_ts_ns=1)
    assert _normalizer().terminal_filled_qty(raw) is None


def test_a_lower_terminal_target_never_lowers_an_earlier_one():
    book = _Book(qty=3)
    assert book.shared.terminal_when_applied(CMD_ID, 2) is False
    assert book.shared.terminal_when_applied(CMD_ID, 0) is False
    assert book.shared.reserved(CMD_ID)
    book.shared.fill_applied(CMD_ID, 2)
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


def test_broker_gone_replaces_an_unknown_hold():
    book = _Book(qty=3)
    assert book.shared.terminal_unknown(CMD_ID, BROKER_ID) is True
    assert book.shared.terminal_held(CMD_ID) is True
    assert book.shared.terminal_when_applied(CMD_ID, 0, broker_gone=True) is True
    assert not book.shared.reserved(CMD_ID)
    assert book.shared.unknown_terminals() == []
    assert book.count("terminal") == 1


def test_broker_gone_keeps_an_earlier_known_target_until_its_deals_land():
    book = _Book(qty=3)
    assert book.shared.terminal_when_applied(CMD_ID, 2) is False
    assert book.shared.terminal_held(CMD_ID) is True
    assert book.shared.terminal_when_applied(CMD_ID, 0, broker_gone=True) is False
    assert book.shared.reserved(CMD_ID)
    book.shared.fill_applied(CMD_ID, 2)
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


def test_unknown_hold_keeps_an_earlier_known_target_and_ignores_an_unreserved_command():
    book = _Book(qty=3)
    assert book.shared.terminal_when_applied(CMD_ID, 2) is False
    assert book.shared.terminal_unknown(CMD_ID, BROKER_ID) is True
    assert book.shared.unknown_terminals() == []
    assert book.shared.terminal_unknown(999, BROKER_ID) is False


class _Client(MagicMock):
    def list_open_orders(self) -> list[Any]:
        self.lookups += 1
        if isinstance(self.open_orders, Exception):
            raise self.open_orders
        return list(self.open_orders)


def _trade(ordno: str = BROKER_ID) -> Any:
    return SimpleNamespace(
        order=SimpleNamespace(ordno=ordno, seqno="1", id="X1"), status=SimpleNamespace(status="Submitted")
    )


@pytest.fixture()
def adapter_env(tmp_path, monkeypatch):
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n  shioaji_soft_cap: 180\n  shioaji_hard_cap: 250\n  window_seconds: 10\n"
        "circuit_breaker:\n  threshold: 5\n  timeout_seconds: 60\n"
    )
    monkeypatch.setattr(adapter_module, "_UNKNOWN_TERMINAL_GRACE_NS", 0)
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as mm,
        patch("hft_platform.order.adapter.LatencyRecorder") as ml,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as md,
    ):
        mm.get.return_value = MagicMock()
        ml.get.return_value = MagicMock()
        md.return_value = MagicMock()
        yield str(cfg)


async def _held_unknown(adapter_env: str, open_orders: Any) -> tuple[_Book, OrderAdapter, _Client, ExecutionRouter]:
    client = _Client()
    client.lookups = 0
    client.open_orders = open_orders
    adapter = OrderAdapter(config_path=adapter_env, order_queue=asyncio.Queue(maxsize=8), broker_client=client)
    book = _Book()
    router, _ = _router(book)
    router.set_fill_tracker(adapter)
    assert adapter._admission is book.shared
    await _drive(router, _cancelled(order_quantity=3))
    assert book.shared.reserved(CMD_ID)
    return book, adapter, client, router


@pytest.mark.asyncio
async def test_unknown_cancel_is_retired_after_the_broker_requery_shows_the_order_gone(adapter_env):
    book, adapter, client, _ = await _held_unknown(adapter_env, [])
    assert await adapter.requery_unknown_terminals() == 1
    assert client.lookups == 1
    assert not book.shared.reserved(CMD_ID)
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_unknown_cancel_stays_reserved_while_the_broker_still_lists_the_order(adapter_env):
    book, adapter, client, _ = await _held_unknown(adapter_env, [_trade()])
    assert await adapter.requery_unknown_terminals() == 0
    assert client.lookups == 1
    assert book.shared.reserved(CMD_ID)
    assert book.pending() == (3, 0)


@pytest.mark.asyncio
async def test_unknown_cancel_stays_reserved_when_the_broker_lookup_fails(adapter_env):
    book, adapter, client, _ = await _held_unknown(adapter_env, RuntimeError("timeout"))
    assert await adapter.requery_unknown_terminals() == 0
    assert client.lookups == 1
    assert book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 0


@pytest.mark.asyncio
async def test_unknown_cancel_requery_waits_out_the_grace_period(adapter_env, monkeypatch):
    book, adapter, client, _ = await _held_unknown(adapter_env, [])
    monkeypatch.setattr(adapter_module, "_UNKNOWN_TERMINAL_GRACE_NS", 3_600_000_000_000)
    assert await adapter.requery_unknown_terminals() == 0
    assert client.lookups == 0
    assert book.shared.reserved(CMD_ID)


@pytest.mark.asyncio
async def test_unknown_cancel_is_retired_by_a_deal_that_beats_the_requery(adapter_env):
    book, adapter, client, router = await _held_unknown(adapter_env, [])
    await _drive(router, _deal("D1", 3))
    assert not book.shared.reserved(CMD_ID)
    assert await adapter.requery_unknown_terminals() == 0
    assert client.lookups == 0
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_sweep_starts_the_requery_that_retires_an_unknown_cancel(adapter_env):
    book, adapter, client, _ = await _held_unknown(adapter_env, [])
    await adapter.sweep_stale_live_orders()
    task = adapter._unknown_requery_task
    assert task is not None
    await task
    assert client.lookups == 1
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_off_mode_adapter_requery_does_nothing(adapter_env):
    client = _Client()
    client.lookups = 0
    client.open_orders = []
    adapter = OrderAdapter(config_path=adapter_env, order_queue=asyncio.Queue(maxsize=8), broker_client=client)
    assert adapter._admission is None
    assert await adapter.requery_unknown_terminals() == 0
    adapter._start_unknown_terminal_requery()
    assert adapter._unknown_requery_task is None
    assert client.lookups == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
@pytest.mark.parametrize("operation", ["Cancel", "UpdatePrice", "UpdateQty", "Amend"])
async def test_rejected_change_keeps_original_order_and_reservation(book, operation, shutdown):
    router, _ = _router(book)
    raw = _order_raw("Failed", op_code="99")
    raw.data["operation"]["op_type"] = operation
    tracker = MagicMock()
    tracker.filled_qty_for.return_value = 0
    router.set_fill_tracker(tracker)
    if shutdown:
        router.raw_queue.put_nowait(raw)
        await router.stop()
    else:
        await _drive(router, raw)
    assert book.pending() == (3, 0)
    assert book.count("terminal") == 0
    router.terminal_handler.assert_not_called()
    tracker.note_terminal.assert_not_called()
    event = router.bus.publish_nowait.call_args.args[0]
    assert event.remaining_qty == 0
    from hft_platform.recorder.mapper import map_event_to_record

    record = map_event_to_record(event, router.normalizer.metadata)
    assert record[1]["status"] == ("CANCEL_REJECTED" if operation == "Cancel" else "CHANGE_REJECTED")
    from hft_platform.strategies.r47_maker import R47MakerStrategy

    strategy = R47MakerStrategy(strategy_id=STRATEGY, max_pos=3)
    strategy._cancel_inflight_targets.add(BROKER_ID)
    strategy._active_buy_oid[SYMBOL] = BROKER_ID
    strategy._pending_buy[SYMBOL] = 3
    strategy.handle_event(MagicMock(), event)
    assert strategy._pending_buy[SYMBOL] == 3
    assert strategy._active_buy_oid[SYMBOL] == BROKER_ID
    assert (BROKER_ID in strategy._cancel_inflight_targets) is (operation != "Cancel")
    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=3))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Unfilled", "NotCancelled", "CancelFailed", "NotFailed"])
async def test_unrecognized_status_substrings_cannot_retire_an_order(book, status):
    router, _ = _router(book)
    raw = _order_raw(status)
    raw.data.pop("operation")
    await _drive(router, raw)
    assert book.pending() == (3, 0)
    router.terminal_handler.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_without_operation_code_needs_explicit_terminal_status(book):
    router, _ = _router(book)
    for status in ("", "Cancelled"):
        raw = _order_raw(status, 3, 3)
        raw.data.pop("operation")
        raw.data["op_type"] = "Cancel"
        await _drive(router, raw)
        assert book.pending() == ((0, 0) if status else (3, 0))


def test_held_cancel_also_blocks_ambiguous_reject_feedback_to_hotpath(book):
    router, _ = _router(book)
    router.hotpath_assembly = MagicMock()
    raw = _cancelled(order_quantity=3)
    cancelled = router.normalizer.normalize_order(raw)
    assert cancelled is not None
    router._admission_order_terminal(cancelled, raw)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
    router.hotpath_assembly.on_order_terminal.assert_not_called()
    failed = _order_raw("Failed")
    failed.data.pop("operation")
    event = router.normalizer.normalize_order(failed)
    assert event is not None
    router._admission_order_terminal(event, failed)
    router.hotpath_assembly.on_order_terminal.assert_not_called()
    assert book.pending() == (3, 0)
    confirmed = _cancelled(order_quantity=3, cancel_quantity=3)
    router._admission_order_terminal(cancelled, confirmed)
    router.hotpath_assembly.on_order_terminal.assert_called_once_with(cancelled, 0)
    assert book.pending() == (0, 0)


def test_terminal_hook_requires_final_status_and_raw_quantity(book):
    router, _ = _router(book)
    submitted = router.normalizer.normalize_order(_order_raw("Submitted"))
    assert submitted is not None
    router._admission_order_terminal(submitted)
    assert book.pending() == (3, 0)
    assert book.shared.unknown_terminals() == []
    cancelled = router.normalizer.normalize_order(_cancelled(3, 3))
    assert cancelled is not None
    router._admission_order_terminal(cancelled)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_held_reject_cannot_free_a_strategy_slot(book, shutdown):
    router, _ = _router(book)
    await _drive(router, _cancelled(order_quantity=3))
    router.terminal_handler.reset_mock()
    failed = _order_raw("Failed")
    failed.data.pop("operation")
    if shutdown:
        router.raw_queue.put_nowait(failed)
        await router.stop()
    else:
        await _drive(router, failed)
    event = router.bus.publish_nowait.call_args.args[0]
    assert event.remaining_qty == 0
    assert event.rejected_operation == "UNRESOLVED"
    from hft_platform.recorder.mapper import map_event_to_record

    record = map_event_to_record(event, router.normalizer.metadata)
    assert record[1]["status"] == "UNRESOLVED_REJECTION"
    router.terminal_handler.assert_not_called()
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listing", [{}, "", (), [None], [{}], [{"id": True}], [{"order_id": " "}], [_trade("other"), {}]]
)
async def test_partial_or_malformed_order_list_keeps_unknown_reserved(adapter_env, listing, monkeypatch):
    book, adapter, client, _ = await _held_unknown(adapter_env, [])
    monkeypatch.setattr(client, "list_open_orders", lambda: listing)
    assert await adapter.requery_unknown_terminals() == 0
    assert book.pending() == (3, 0)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
