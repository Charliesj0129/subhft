"""ExecutionRouter settles the pending ledger after PositionStore applied a fill, and retires it on a terminal.

Every scenario ends with the pending quantity at zero and exactly one retirement of the reservation.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import hft_platform.execution.fill_dlq as fill_dlq_module
from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus, PositionDelta, Side
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, StormGuardState
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.risk import admission as adm

SYMBOL = "TMFK6"
STRATEGY = "S1"
ORDER_KEY = "S1:1"


def _fill(fill_id: str = "F1", qty: int = 1, strategy_id: str = STRATEGY, order_key: str = ORDER_KEY) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        account_id="acct",
        order_id="ORD1",
        strategy_id=strategy_id,
        symbol=SYMBOL,
        side=Side.BUY,
        qty=qty,
        price=200_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=10_000,
        match_ts_ns=1_000 + len(fill_id),
        client_order_id=order_key,
    )


def _status(status: OrderStatus, filled: int = 0, submitted: int = 2, order_key: str = ORDER_KEY) -> OrderEvent:
    return OrderEvent(
        order_id="ORD1",
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        status=status,
        submitted_qty=submitted,
        filled_qty=filled,
        remaining_qty=max(0, submitted - filled),
        price=200_000_000,
        side=Side.BUY,
        ingest_ts_ns=10_000,
        broker_ts_ns=9_000,
        client_order_id=order_key,
    )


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


def _store(trail: list[str] | None = None) -> MagicMock:
    store = MagicMock()
    store.positions = {}

    async def on_fill_async(fill: Any) -> PositionDelta:
        if trail is not None:
            trail.append("store")
        return _delta()

    store.on_fill_async = AsyncMock(side_effect=on_fill_async)
    store.on_fill = MagicMock(return_value=_delta())
    return store


class _Book:
    """One admitted BUY of two lots on S1:1 with the records its ledger journalled."""

    def __init__(self, trail: list[str] | None = None, qty: int = 2) -> None:
        self.records: list[dict[str, Any]] = []
        self.trail = trail

        def sink(record: dict[str, Any]) -> None:
            self.records.append(record)
            if trail is not None:
                trail.append(record["op"])

        self.shared = adm.SharedAdmission(
            account_provider=lambda: "acct",
            position_provider=lambda symbol, strategy: 0,
            limit_provider=lambda strategy: 5,
            reduce_only_provider=lambda strategy: False,
            journal=sink,
        )
        intent = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, 10_000, qty, TIF.LIMIT)
        self.cmd = OrderCommand(cmd_id=11, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.NORMAL)
        assert self.shared.admit(self.cmd) == (True, "OK")
        self.shared.mark_sent(11)

    def pending(self) -> tuple[int, int]:
        return self.shared.pending_quantities(SYMBOL, STRATEGY)

    def count(self, op: str) -> int:
        return [record["op"] for record in self.records].count(op)


@pytest.fixture
def book() -> _Book:
    return _Book()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fill_dedup.jsonl"))
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))


@pytest.fixture
def dlq(monkeypatch: pytest.MonkeyPatch, tmp_path) -> OrphanedFillDLQ:
    queue = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    monkeypatch.setattr(fill_dlq_module, "_dlq", queue)
    return queue


def _router(book: _Book | None, store: Any = None) -> ExecutionRouter:
    risk = SimpleNamespace(admission=book.shared) if book is not None else None
    router = ExecutionRouter(
        MagicMock(),
        asyncio.Queue(),
        {},
        store if store is not None else _store(),
        MagicMock(),
        risk_engine=risk,
    )
    router.normalizer._resolve_strategy_id = lambda raw: STRATEGY
    return router


def _raw_for(item: Any) -> RawExecEvent:
    if isinstance(item, OrderEvent):
        remaining = max(0, item.submitted_qty - item.filled_qty)
        status_block = {"order_quantity": item.submitted_qty, "cancel_quantity": remaining}
        return RawExecEvent(topic="order", data={"status": status_block}, ingest_ts_ns=10_000)
    return RawExecEvent(topic="deal", data={}, ingest_ts_ns=10_000)


async def _drive(router: ExecutionRouter, *items: Any) -> None:
    fills = iter([item for item in items if isinstance(item, FillEvent)])
    orders = iter([item for item in items if isinstance(item, OrderEvent)])
    router.normalizer.normalize_fill = lambda raw: next(fills)
    router.normalizer.normalize_order = lambda raw: next(orders)
    for item in items:
        router.raw_queue.put_nowait(_raw_for(item))
    router.running = True
    task = asyncio.create_task(router._run_router_loop())
    await router.raw_queue.join()
    router.running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_partial_then_full_fill_returns_pending_to_zero_once(book):
    router = _router(book)
    await _drive(router, _fill("F1", 1))
    assert book.pending() == (1, 0)
    await _drive(router, _fill("F2", 1))
    assert book.pending() == (0, 0)
    assert not book.shared.reserved(11)
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 2


@pytest.mark.asyncio
async def test_filled_status_after_the_last_deal_adds_no_second_release(book):
    router = _router(book)
    await _drive(router, _fill("F1", 1), _fill("F2", 1), _status(OrderStatus.FILLED, filled=2))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert len(book.shared) == 0


@pytest.mark.asyncio
async def test_cancel_without_a_fill_returns_pending_to_zero_once(book):
    router = _router(book)
    await _drive(router, _status(OrderStatus.CANCELLED))
    assert book.pending() == (0, 0)
    await _drive(router, _status(OrderStatus.CANCELLED))
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 0
    assert len(book.shared) == 0


@pytest.mark.asyncio
async def test_cancel_after_a_partial_fill_releases_only_the_remainder_once(book):
    router = _router(book)
    await _drive(router, _fill("F1", 1), _status(OrderStatus.CANCELLED, filled=1))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 1


@pytest.mark.asyncio
async def test_reject_status_after_send_returns_pending_to_zero_once(book):
    router = _router(book)
    await _drive(router, _status(OrderStatus.FAILED))
    await _drive(router, _status(OrderStatus.FAILED))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert len(book.shared) == 0


@pytest.mark.asyncio
async def test_filled_status_before_the_deal_holds_the_reservation_until_the_deal_applies(book):
    router = _router(book)
    await _drive(router, _status(OrderStatus.FILLED, filled=0))
    assert book.pending() == (2, 0)
    assert book.shared.reserved(11)
    assert book.count("terminal") == 0
    await _drive(router, _fill("F1", 2))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert len(book.shared) == 0


@pytest.mark.asyncio
async def test_cancel_reporting_a_fill_before_its_deal_waits_for_the_deal(book):
    router = _router(book)
    await _drive(router, _status(OrderStatus.CANCELLED, filled=1))
    assert book.pending() == (2, 0)
    await _drive(router, _fill("F1", 1))
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_orphan_fill_with_an_earlier_terminal_is_settled_once_by_the_dlq_retry(book, dlq):
    router = _router(book)
    router._phantom_resolver = None
    await _drive(router, _fill("F1", 2, strategy_id="UNKNOWN"), _status(OrderStatus.FILLED, filled=0))
    assert dlq.count == 1
    assert book.pending() == (2, 0)
    assert book.count("settle_external") == 0
    await router._retry_orphaned_fills()
    assert dlq.count == 0
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 1
    await router._retry_orphaned_fills()
    assert book.count("terminal") == 1
    assert book.count("settle_external") == 1


@pytest.mark.asyncio
async def test_dlq_retry_does_not_count_a_redelivered_fill_twice(book, dlq):
    router = _router(book)
    router._phantom_resolver = None
    await _drive(router, _fill("F1", 1, strategy_id="UNKNOWN"))
    await router._retry_orphaned_fills()
    assert book.pending() == (1, 0)
    assert book.count("settle_external") == 1
    await _drive(router, _fill("F1", 1))
    assert book.pending() == (1, 0)
    assert book.count("settle_external") == 1
    assert book.shared.applied(11) == 1


@pytest.mark.asyncio
async def test_a_fill_delivered_twice_settles_the_reservation_once(book):
    router = _router(book)
    await _drive(router, _fill("F1", 1), _fill("F1", 1))
    assert book.pending() == (1, 0)
    assert book.count("settle_external") == 1
    assert book.shared.applied(11) == 1


@pytest.mark.asyncio
async def test_fill_is_settled_only_after_the_position_store_applied_it():
    trail: list[str] = []
    book = _Book(trail)
    router = _router(book, store=_store(trail))
    trail.clear()
    await _drive(router, _fill("F1", 1))
    assert trail == ["store", "settle_external"]


@pytest.mark.asyncio
async def test_a_failed_position_apply_leaves_the_reservation_untouched(book):
    store = _store()
    store.on_fill_async = AsyncMock(side_effect=RuntimeError("store down"))
    router = _router(book, store=store)
    await _drive(router, _fill("F1", 1))
    assert book.pending() == (2, 0)
    assert book.count("settle_external") == 0
    assert book.shared.reserved(11)


@pytest.mark.asyncio
async def test_fills_and_terminals_of_an_unreserved_order_change_nothing(book):
    router = _router(book)
    await _drive(router, _fill("F9", 1, order_key="S1:77"), _status(OrderStatus.CANCELLED, order_key="S1:77"))
    assert book.pending() == (2, 0)
    assert book.count("settle_external") == 0
    assert book.count("terminal") == 0


@pytest.mark.asyncio
async def test_recover_fill_gaps_settles_a_resolved_fill_once(book, dlq):
    router = _router(book)
    dlq.add(_fill("F1", 1, strategy_id="UNKNOWN"))
    result = await router.recover_fill_gaps()
    assert result["resolved"] == 1
    assert book.pending() == (1, 0)
    assert book.count("settle_external") == 1


@pytest.mark.asyncio
async def test_shutdown_drain_settles_a_queued_deal_once(book):
    router = _router(book)
    router.normalizer.normalize_fill = lambda raw: _fill("F1", 2)
    router.raw_queue.put_nowait(RawExecEvent(topic="deal", data={}, ingest_ts_ns=10_000))
    drained = await router.stop(drain_timeout_s=1.0)
    assert drained == 1
    assert book.pending() == (0, 0)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_off_mode_router_has_no_admission_and_applies_fills_unchanged():
    store = _store()
    router = _router(None, store=store)
    assert router._admission is None
    await _drive(router, _fill("F1", 1), _status(OrderStatus.CANCELLED, filled=1))
    store.on_fill_async.assert_awaited_once()


def test_a_risk_engine_that_is_not_a_shared_admission_owner_leaves_the_hooks_off():
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, _store(), MagicMock(), risk_engine=MagicMock())
    assert router._admission is None
    router.set_risk_engine(SimpleNamespace(admission=None))
    assert router._admission is None


def test_binding_hands_the_admission_to_the_fill_tracker_in_either_order(book):
    tracker = MagicMock()
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, _store(), MagicMock())
    router.set_risk_engine(SimpleNamespace(admission=book.shared))
    router.set_fill_tracker(tracker)
    tracker.set_admission.assert_called_once_with(book.shared)

    other = MagicMock()
    router2 = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, _store(), MagicMock())
    router2.set_fill_tracker(other)
    other.set_admission.assert_not_called()
    router2.set_risk_engine(SimpleNamespace(admission=book.shared))
    other.set_admission.assert_called_once_with(book.shared)
