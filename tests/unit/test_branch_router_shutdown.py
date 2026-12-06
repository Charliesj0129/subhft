"""Branch gaps in ExecutionRouter.stop(): the shutdown drain of queued order, deal and tick events."""

from __future__ import annotations

import asyncio
import time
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


@pytest.mark.asyncio
async def test_stop_clears_the_retry_tick_flag_for_a_queued_tick_without_counting_it_as_drained(make_router):
    router = make_router()
    router._dlq_retry_tick_pending = True
    router.raw_queue.put_nowait(_raw("_dlq_retry_tick"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    assert router._dlq_retry_tick_pending is False
    assert router.raw_queue.empty()


@pytest.mark.asyncio
async def test_stop_drains_a_terminal_order_when_the_handler_cannot_be_called(make_router):
    router = make_router(terminal_handler=object())
    event = _order_event(OrderStatus.CANCELLED)
    router.normalizer.normalize_order = lambda raw: event
    router.raw_queue.put_nowait(_raw("order"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    router.bus.publish_nowait.assert_called_once_with(event)


@pytest.mark.asyncio
async def test_stop_calls_a_synchronous_terminal_state_method_once(make_router):
    calls: list[tuple[str, str]] = []

    class Handler:
        def on_terminal_state(self, strategy_id: str, order_id: str) -> None:
            calls.append((strategy_id, order_id))

    router = make_router(terminal_handler=Handler())
    router.normalizer.normalize_order = lambda raw: _order_event(OrderStatus.CANCELLED, "O7")
    router.raw_queue.put_nowait(_raw("order"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    assert calls == [("S1", "O7")]


@pytest.mark.asyncio
async def test_stop_discards_an_event_with_an_unknown_topic_without_normalizing_it(make_router):
    router = make_router()
    router.normalizer = MagicMock()
    router.raw_queue.put_nowait(_raw("heartbeat"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    assert router.raw_queue.empty()
    router.normalizer.normalize_order.assert_not_called()
    router.normalizer.normalize_fill.assert_not_called()
    router.position_store.on_fill.assert_not_called()


@pytest.mark.asyncio
async def test_stop_ignores_a_falsy_normalizer_result_for_a_deal(make_router, module_log_sink):
    events = module_log_sink(router_module)
    router = make_router()
    router.normalizer.normalize_fill = lambda raw: 0
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    router.position_store.on_fill.assert_not_called()
    router.metrics.fill_normalization_failed_total.inc.assert_not_called()
    assert [e for e in events if e["event"] == "shutdown_drain_error"] == []


@pytest.mark.asyncio
async def test_stop_skips_a_deal_the_legacy_window_recognises_as_already_booked(make_router):
    router = make_router()
    fill = _fill(fill_id="LEGACY1", match_ts_ns=1_000)
    router.normalizer.normalize_fill = lambda raw: fill
    router._legacy_fill_ids = {"LEGACY1"}
    router._legacy_fill_deadline_seconds = time.monotonic() + 600
    router._legacy_fill_boundary_ns = 9_223_372_036_854_775_807
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    router.position_store.on_fill.assert_not_called()
    assert fill_dedup_key(fill) not in router._seen_fill_ids
    router.metrics.duplicate_fill_total.inc.assert_called_once_with()


@pytest.mark.parametrize("resolved", ["UNKNOWN", None, ""], ids=["unknown_sentinel", "none", "empty"])
@pytest.mark.asyncio
async def test_stop_routes_an_unattributable_fill_to_the_dlq_when_the_phantom_resolver_finds_nothing(
    make_router, dlq, resolved
):
    router = make_router()
    router.set_phantom_resolver(lambda fill: resolved)
    router.normalizer.normalize_fill = lambda raw: _fill(strategy_id="UNKNOWN")
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    assert dlq.count == 1
    router.position_store.on_fill.assert_not_called()
    router.metrics.orphaned_fill_total.inc.assert_called_once_with()


@pytest.mark.asyncio
async def test_stop_applies_a_phantom_resolved_fill_without_the_reconciled_counter(make_router, module_log_sink):
    events = module_log_sink(router_module)
    router = make_router(metrics=_stub_metrics("phantom_fill_reconciled_total"))
    router.set_phantom_resolver(lambda fill: "R47_MAKER_TMF")
    router.normalizer.normalize_fill = lambda raw: _fill(strategy_id="UNKNOWN")
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    applied = router.position_store.on_fill.call_args.args[0]
    assert applied.strategy_id == "R47_MAKER_TMF"
    router.metrics.orphaned_fill_total.inc.assert_not_called()
    assert [e["event"] for e in events if e["event"] == "shutdown_drain_phantom_reconciled"] == [
        "shutdown_drain_phantom_reconciled"
    ]


@pytest.mark.asyncio
async def test_stop_does_not_queue_or_wal_write_an_unmappable_orphaned_fill(
    make_router, monkeypatch, dlq, module_log_sink
):
    events = module_log_sink(router_module)
    monkeypatch.setattr(MAPPER_PATH, lambda *args, **kwargs: None)
    recorder_queue: asyncio.Queue = asyncio.Queue()
    router = make_router(recorder_queue=recorder_queue, symbol_metadata=object())
    router._wal_fallback_write = MagicMock()
    router.normalizer.normalize_fill = lambda raw: _fill(strategy_id="UNKNOWN")
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    assert dlq.count == 1
    assert recorder_queue.empty()
    router._wal_fallback_write.assert_not_called()
    assert [e for e in events if e["event"] == "shutdown_drain_error"] == []


@pytest.mark.asyncio
async def test_stop_stamps_a_drained_fill_with_the_trace_id_of_its_order(make_router):
    router = make_router(order_id_map={"ORD1": "S1:1"}, cmd_trace_id_map={"S1:1": "trace-xyz"})
    router.normalizer.normalize_fill = lambda raw: _fill(order_id="ORD1")
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    assert router.position_store.on_fill.call_args.args[0].trace_id == "trace-xyz"


@pytest.mark.asyncio
async def test_stop_leaves_a_deal_unregistered_when_the_position_store_cannot_apply_fills(make_router, module_log_sink):
    events = module_log_sink(router_module)
    fill = _fill()
    router = make_router(position_store=SimpleNamespace())
    router.normalizer.normalize_fill = lambda raw: fill
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    assert fill_dedup_key(fill) not in router._seen_fill_ids
    assert [e for e in events if e["event"] == "shutdown_drain_error"] == []


@pytest.mark.asyncio
async def test_stop_applies_a_drained_fill_when_the_risk_engine_has_no_notify_hook(make_router):
    router = make_router(position_store=_position_store(realized_pnl=500), risk_engine=SimpleNamespace())
    router.normalizer.normalize_fill = lambda raw: _fill()
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    router.position_store.on_fill.assert_called_once()
    router.bus.publish_many_nowait.assert_called_once()


@pytest.mark.asyncio
async def test_stop_reports_a_drained_fill_pnl_net_of_its_fee_to_the_risk_engine(make_router):
    risk = SimpleNamespace(notify_fill_pnl=MagicMock())
    router = make_router(position_store=_position_store(realized_pnl=500), risk_engine=risk)
    router.normalizer.normalize_fill = lambda raw: _fill(fee=120)
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 1
    risk.notify_fill_pnl.assert_called_once_with("S1", 380)


@pytest.mark.asyncio
async def test_stop_does_not_apply_a_fill_whose_key_was_registered_while_its_phantom_resolution_ran(make_router):
    router = make_router()
    fill = _fill(strategy_id="UNKNOWN")
    router.normalizer.normalize_fill = lambda raw: fill

    def resolver_that_registers_the_key(candidate: Any) -> str:
        router._register_fill_dedup_key(fill_dedup_key(candidate))
        return "R47_MAKER_TMF"

    router.set_phantom_resolver(resolver_that_registers_the_key)
    router.raw_queue.put_nowait(_raw("deal"))

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    router.position_store.on_fill.assert_not_called()


@pytest.mark.asyncio
async def test_stop_preserves_raw_deal_without_symbol_for_normalization_failure_dlq(make_router):
    router = make_router()
    router._wal_fallback_write = MagicMock()
    raw = RawExecEvent(
        topic="deal",
        data={"quantity": 1, "action": "Buy", "price": 100, "seqno": "S1", "account_id": "A1", "ts": 1_700_000_000},
        ingest_ts_ns=5,
    )
    original_data = dict(raw.data)
    router.raw_queue.put_nowait(raw)

    drained = await router.stop(drain_timeout_s=1.0)

    assert drained == 0
    router.position_store.on_fill.assert_not_called()
    router.metrics.fill_normalization_failed_total.inc.assert_called_once_with()
    router._wal_fallback_write.assert_called_once_with("deal_normalization_failed", raw.data)
    assert router._wal_fallback_write.call_args.args[1] is raw.data
    assert raw.data == original_data
