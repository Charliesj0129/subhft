"""Branch gaps in ExecutionRouter DLQ retry, gap recovery and the WAL fallback writer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import hft_platform.execution.fill_dlq as fill_dlq_module
import hft_platform.execution.router as router_module
from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus, PositionDelta, Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key

MAPPER_PATH = "hft_platform.recorder.mapper.map_event_to_record"


def _stub_metrics(*absent: str) -> MagicMock:
    metrics = MagicMock()
    for name in absent:
        delattr(metrics, name)
    return metrics


def _fill(**overrides: Any) -> FillEvent:
    fields: dict[str, Any] = {
        "fill_id": "F1",
        "account_id": "A1",
        "order_id": "ORD1",
        "strategy_id": "S1",
        "symbol": "TMFK6",
        "side": Side.BUY,
        "qty": 1,
        "price": 200_000_000,
        "fee": 0,
        "tax": 0,
        "ingest_ts_ns": 10_000,
        "match_ts_ns": 1_000,
    }
    fields.update(overrides)
    return FillEvent(**fields)


def _order_event(status: OrderStatus = OrderStatus.SUBMITTED, order_id: str = "O1") -> OrderEvent:
    return OrderEvent(
        order_id=order_id,
        strategy_id="S1",
        symbol="TMFK6",
        status=status,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=200_000_000,
        side=Side.BUY,
        ingest_ts_ns=10_000,
        broker_ts_ns=9_000,
    )


def _delta(realized_pnl: int = 0) -> PositionDelta:
    return PositionDelta(
        account_id="A1",
        strategy_id="S1",
        symbol="TMFK6",
        net_qty=1,
        avg_price=200_000_000,
        realized_pnl=realized_pnl,
        unrealized_pnl=0,
        delta_source="FILL",
    )


def _position_store(realized_pnl: int = 0) -> MagicMock:
    store = MagicMock()
    store.positions = {}
    store.on_fill_async = AsyncMock(return_value=_delta(realized_pnl))
    store.on_fill = MagicMock(return_value=_delta(realized_pnl))
    return store


@pytest.fixture
def make_router(monkeypatch: pytest.MonkeyPatch):
    def _make(
        *,
        metrics: MagicMock | None = None,
        position_store: Any = None,
        risk_engine: Any = None,
        recorder_queue: asyncio.Queue | None = None,
        symbol_metadata: Any = None,
        terminal_handler: Any = None,
        order_id_map: dict[str, str] | None = None,
        cmd_trace_id_map: dict[str, str] | None = None,
        wal_writer: Any = None,
    ) -> ExecutionRouter:
        stub = metrics if metrics is not None else _stub_metrics()
        monkeypatch.setattr(
            "hft_platform.observability.metrics.MetricsRegistry.get",
            staticmethod(lambda: stub),
        )
        return ExecutionRouter(
            MagicMock(),
            asyncio.Queue(),
            order_id_map if order_id_map is not None else {},
            position_store if position_store is not None else _position_store(),
            terminal_handler if terminal_handler is not None else MagicMock(),
            risk_engine=risk_engine,
            cmd_trace_id_map=cmd_trace_id_map,
            recorder_queue=recorder_queue,
            symbol_metadata=symbol_metadata,
            wal_writer=wal_writer,
        )

    return _make


@pytest.fixture
def dlq(monkeypatch: pytest.MonkeyPatch, tmp_path) -> OrphanedFillDLQ:
    queue = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    monkeypatch.setattr(fill_dlq_module, "_dlq", queue)
    return queue


def _raw(topic: str) -> RawExecEvent:
    return RawExecEvent(topic=topic, data={}, ingest_ts_ns=10_000)


def _resolve_as(router: ExecutionRouter, strategy_id: str) -> None:
    router.normalizer._resolve_strategy_id = lambda raw: strategy_id


@pytest.mark.asyncio
async def test_dlq_retry_stamps_a_resolved_fill_with_the_trace_id_of_its_order(make_router, dlq):
    store = _position_store()
    router = make_router(position_store=store, cmd_trace_id_map={"S1:1": "trace-dlq"})
    _resolve_as(router, "R47_MAKER_TMF")
    dlq.add(_fill(strategy_id="UNKNOWN", client_order_id="S1:1"))

    await router._retry_orphaned_fills()

    applied = store.on_fill_async.await_args.args[0]
    assert applied.trace_id == "trace-dlq"
    assert applied.strategy_id == "R47_MAKER_TMF"
    assert dlq.count == 0


@pytest.mark.asyncio
async def test_dlq_retry_applies_a_resolved_fill_when_the_risk_engine_has_no_notify_hook(make_router, dlq):
    store = _position_store(realized_pnl=500)
    router = make_router(position_store=store, risk_engine=SimpleNamespace())
    _resolve_as(router, "R47_MAKER_TMF")
    dlq.add(_fill(strategy_id="UNKNOWN"))

    await router._retry_orphaned_fills()

    store.on_fill_async.assert_awaited_once()
    router.bus.publish_many_nowait.assert_called_once()
    assert dlq.count == 0


@pytest.mark.asyncio
async def test_dlq_retry_reports_resolved_fill_pnl_net_of_the_fee_to_the_risk_engine(make_router, dlq):
    risk = SimpleNamespace(notify_fill_pnl=MagicMock())
    router = make_router(position_store=_position_store(realized_pnl=500), risk_engine=risk)
    _resolve_as(router, "R47_MAKER_TMF")
    dlq.add(_fill(strategy_id="UNKNOWN", fee=120))

    await router._retry_orphaned_fills()

    risk.notify_fill_pnl.assert_called_once_with("R47_MAKER_TMF", 380)


@pytest.mark.asyncio
async def test_dlq_retry_applies_every_resolved_fill_even_when_a_record_cannot_be_mapped(make_router, monkeypatch, dlq):
    monkeypatch.setattr(MAPPER_PATH, lambda *args, **kwargs: None)
    recorder_queue: asyncio.Queue = asyncio.Queue()
    store = _position_store()
    router = make_router(position_store=store, recorder_queue=recorder_queue, symbol_metadata=object())
    _resolve_as(router, "R47_MAKER_TMF")
    dlq.add(_fill(fill_id="F1", strategy_id="UNKNOWN"))
    dlq.add(_fill(fill_id="F2", strategy_id="UNKNOWN"))

    await router._retry_orphaned_fills()

    assert store.on_fill_async.await_count == 2
    assert recorder_queue.empty()
    assert dlq.count == 0
    router.metrics.dlq_retry_resolved_total.inc.assert_called_once_with(2)


@pytest.mark.asyncio
async def test_recover_fill_gaps_applies_a_resolved_fill_and_registers_its_dedup_key(make_router, dlq):
    store = _position_store()
    router = make_router(position_store=store)
    _resolve_as(router, "R47_MAKER_TMF")
    fill = _fill(strategy_id="UNKNOWN")
    dlq.add(fill)

    result = await router.recover_fill_gaps()

    assert result == {"resolved": 1, "unresolved": 0, "skipped_dedup": 0}
    store.on_fill.assert_called_once_with(fill)
    assert fill_dedup_key(fill) in router._seen_fill_ids


@pytest.mark.asyncio
async def test_recover_fill_gaps_does_not_mark_a_fill_applied_when_the_store_cannot_apply_it(make_router, dlq):
    router = make_router(position_store=SimpleNamespace())
    _resolve_as(router, "R47_MAKER_TMF")
    fill = _fill(strategy_id="UNKNOWN")
    dlq.add(fill)

    result = await router.recover_fill_gaps()

    assert fill_dedup_key(fill) not in router._seen_fill_ids
    assert result["resolved"] == 0


@pytest.mark.asyncio
async def test_wal_fallback_without_a_writer_logs_data_loss_and_increments_the_loss_counter(make_router):
    router = make_router()

    task = router._wal_fallback_write("fills", _fill())

    assert task is None
    router.metrics.exec_fill_data_loss_total.inc.assert_called_once_with()


@pytest.mark.asyncio
async def test_wal_fallback_without_a_writer_survives_a_registry_with_no_loss_counter(make_router):
    router = make_router(metrics=_stub_metrics("exec_fill_data_loss_total"))

    task = router._wal_fallback_write("fills", _fill())

    assert task is None


@pytest.mark.asyncio
async def test_wal_fallback_writes_through_when_the_registry_has_no_fallback_counter(make_router):
    writer = SimpleNamespace(write=AsyncMock(return_value=True))
    router = make_router(metrics=_stub_metrics("recorder_exec_wal_fallback_total"), wal_writer=writer)
    fill = _fill()

    task = router._wal_fallback_write("fills", fill)
    assert task is not None
    await task

    writer.write.assert_awaited_once_with("fills", [fill])


@pytest.mark.asyncio
async def test_wal_fallback_counts_each_write_by_topic_when_the_registry_has_the_counter(make_router):
    writer = SimpleNamespace(write=AsyncMock(return_value=True))
    router = make_router(wal_writer=writer)

    task = router._wal_fallback_write("fills", _fill())
    assert task is not None
    await task

    router.metrics.recorder_exec_wal_fallback_total.labels.assert_called_once_with(topic="fills")
    router.metrics.recorder_exec_wal_fallback_total.labels.return_value.inc.assert_called_once_with()


async def _failed_write_never_finishes(topic: str, rows: list[Any]) -> bool:
    await asyncio.Event().wait()
    return True


async def _failed_write_raises(topic: str, rows: list[Any]) -> bool:
    raise OSError("wal disk full")


async def _failed_write_is_rejected(topic: str, rows: list[Any]) -> bool:
    return False


@pytest.mark.parametrize(
    ("write", "log_event"),
    [
        (_failed_write_never_finishes, "wal_fallback_async_cancelled"),
        (_failed_write_raises, "wal_fallback_async_failed"),
        (_failed_write_is_rejected, "wal_fallback_async_rejected"),
    ],
    ids=["cancelled", "raised", "rejected"],
)
@pytest.mark.parametrize("counter_present", [True, False], ids=["counter", "no_counter"])
@pytest.mark.asyncio
async def test_wal_fallback_failure_is_logged_and_counted_only_when_the_counter_exists(
    make_router, module_log_sink, write, log_event, counter_present
):
    events = module_log_sink(router_module)
    callback_errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: callback_errors.append(context))
    metrics = _stub_metrics() if counter_present else _stub_metrics("recorder_exec_wal_fallback_failure_total")
    router = make_router(metrics=metrics, wal_writer=SimpleNamespace(write=write))

    task = router._wal_fallback_write("fills", _fill())
    assert task is not None
    await asyncio.sleep(0)
    if write is _failed_write_never_finishes:
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert [e["event"] for e in events if e["event"] == log_event] == [log_event]
    assert callback_errors == []
    if counter_present:
        metrics.recorder_exec_wal_fallback_failure_total.labels.assert_called_once_with(topic="fills")
        metrics.recorder_exec_wal_fallback_failure_total.labels.return_value.inc.assert_called_once_with()


@pytest.mark.parametrize("counter_present", [True, False], ids=["counter", "no_counter"])
@pytest.mark.asyncio
async def test_wal_fallback_that_cannot_start_the_write_returns_none_and_counts_the_failure(
    make_router, module_log_sink, counter_present
):
    events = module_log_sink(router_module)
    metrics = _stub_metrics() if counter_present else _stub_metrics("recorder_exec_wal_fallback_failure_total")

    def exploding_write(topic: str, rows: list[Any]) -> None:
        raise RuntimeError("writer closed")

    router = make_router(metrics=metrics, wal_writer=SimpleNamespace(write=exploding_write))

    task = router._wal_fallback_write("fills", _fill())

    assert task is None
    assert [e["event"] for e in events if e["event"] == "wal_fallback_failed"] == ["wal_fallback_failed"]
    if counter_present:
        metrics.recorder_exec_wal_fallback_failure_total.labels.assert_called_once_with(topic="fills")
