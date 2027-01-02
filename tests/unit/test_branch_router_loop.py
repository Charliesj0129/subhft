"""Branch gaps in ExecutionRouter: the main loop, the DLQ retry ticker and the dedup-flush helpers."""

from __future__ import annotations

import asyncio
import contextlib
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
from hft_platform.execution.router import ExecutionRouter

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
        cmd_created_ns_map: dict[str, int] | None = None,
        cmd_trace_id_map: dict[str, str] | None = None,
    ) -> ExecutionRouter:
        stub = metrics if metrics is not None else _stub_metrics()
        monkeypatch.setattr(
            "hft_platform.observability.metrics.MetricsRegistry.get",
            staticmethod(lambda: stub),
        )
        bus = MagicMock()
        return ExecutionRouter(
            bus,
            asyncio.Queue(),
            {},
            position_store if position_store is not None else _position_store(),
            terminal_handler if terminal_handler is not None else MagicMock(),
            risk_engine=risk_engine,
            cmd_created_ns_map=cmd_created_ns_map,
            cmd_trace_id_map=cmd_trace_id_map,
            recorder_queue=recorder_queue,
            symbol_metadata=symbol_metadata,
        )

    return _make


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
    await router.flush_fill_dedup()


def _deal() -> RawExecEvent:
    return RawExecEvent(topic="deal", data={}, ingest_ts_ns=10_000)


def _order() -> RawExecEvent:
    return RawExecEvent(topic="order", data={}, ingest_ts_ns=10_000)


def _serve_fill(router: ExecutionRouter, fill: Any) -> None:
    router.normalizer.normalize_fill = lambda raw: fill


@pytest.fixture
def dlq(monkeypatch: pytest.MonkeyPatch, tmp_path) -> OrphanedFillDLQ:
    queue = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    monkeypatch.setattr(fill_dlq_module, "_dlq", queue)
    return queue


def test_legacy_fill_check_does_not_rewrite_a_synthetic_id_that_has_a_different_shape(make_router):
    router = make_router()
    match_ts = 1_700_000_000_123_456_789
    rounded = int(float(match_ts))
    assert rounded != match_ts
    router._legacy_fill_ids = {f"synth_TMFK6|ORD1|BUY|200000000|1|{rounded}"}
    router._legacy_fill_deadline_seconds = time.monotonic() + 600
    router._legacy_fill_boundary_ns = 9_223_372_036_854_775_807
    unrelated = _fill(fill_id="synth_other", match_ts_ns=match_ts)
    rebuilt = _fill(fill_id=f"synth_TMFK6|ORD1|BUY|200000000|1|{match_ts}", match_ts_ns=match_ts)

    assert router._is_legacy_fill_duplicate(unrelated) is False
    assert router._is_legacy_fill_duplicate(rebuilt) is True


@pytest.mark.asyncio
async def test_trailing_dedup_flush_is_not_rearmed_while_one_is_already_pending(make_router):
    router = make_router()
    pending = MagicMock()
    router._fill_dedup_trailing_handle = pending

    router._schedule_trailing_fill_dedup_persist(time.monotonic())

    assert router._fill_dedup_trailing_handle is pending
    router._fill_dedup_trailing_handle = None
    router._schedule_trailing_fill_dedup_persist(time.monotonic())
    armed = router._fill_dedup_trailing_handle
    assert isinstance(armed, asyncio.TimerHandle)
    router._cancel_trailing_fill_dedup_persist()
    assert router._fill_dedup_trailing_handle is None


def test_cancelling_the_trailing_dedup_flush_cancels_the_handle_and_clears_it(make_router):
    router = make_router()
    handle = MagicMock()
    router._fill_dedup_trailing_handle = handle

    router._cancel_trailing_fill_dedup_persist()

    handle.cancel.assert_called_once_with()
    assert router._fill_dedup_trailing_handle is None


def test_order_key_for_a_fill_with_no_client_order_id_and_no_order_id_is_none(make_router):
    router = make_router()
    resolver = MagicMock()
    resolver.resolve_order_key_candidate.return_value = "S1:9"
    router.normalizer.order_id_resolver = resolver

    assert router._resolve_order_key_for_fill(SimpleNamespace(client_order_id="", order_id="")) is None
    assert router._resolve_order_key_for_fill(SimpleNamespace(client_order_id="S1:7", order_id="")) == "S1:7"
    resolver.resolve_order_key_candidate.assert_not_called()
    assert router._resolve_order_key_for_fill(SimpleNamespace(client_order_id="", order_id="B1")) == "S1:9"
    resolver.resolve_order_key_candidate.assert_called_once_with("B1")


@pytest.mark.asyncio
async def test_dlq_retry_ticker_never_sleeps_when_the_router_is_not_running(make_router, monkeypatch):
    router = make_router()
    router.running = False

    async def fake_sleep(_delay: float) -> None:
        raise AssertionError("ticker slept while the router was stopped")

    monkeypatch.setattr(router_module.asyncio, "sleep", fake_sleep)

    await router._periodic_dlq_retry_ticks()

    assert router.raw_queue.empty()


@pytest.mark.asyncio
async def test_dlq_retry_ticker_stops_without_a_tick_when_the_router_stops_during_the_sleep(make_router, monkeypatch):
    router = make_router()
    router.running = True
    monkeypatch.setattr(fill_dlq_module, "_dlq", SimpleNamespace(count=3, needs_sync=False))

    async def fake_sleep(_delay: float) -> None:
        router.running = False

    monkeypatch.setattr(router_module.asyncio, "sleep", fake_sleep)

    await router._periodic_dlq_retry_ticks()

    assert router.raw_queue.empty()
    assert router._dlq_retry_tick_pending is False


@pytest.mark.parametrize(
    ("dlq_object", "pending"),
    [
        (None, False),
        (SimpleNamespace(count=0, needs_sync=False), False),
        (SimpleNamespace(count=3, needs_sync=False), True),
    ],
    ids=["no_dlq", "empty_dlq", "tick_already_pending"],
)
@pytest.mark.asyncio
async def test_dlq_retry_ticker_enqueues_nothing_when_no_retry_is_due(make_router, monkeypatch, dlq_object, pending):
    router = make_router()
    router.running = True
    router._dlq_retry_tick_pending = pending
    monkeypatch.setattr(fill_dlq_module, "_dlq", dlq_object)
    sleeps = 0

    async def fake_sleep(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            router.running = False

    monkeypatch.setattr(router_module.asyncio, "sleep", fake_sleep)

    await router._periodic_dlq_retry_ticks()

    assert sleeps == 2
    assert router.raw_queue.empty()
    assert router._dlq_retry_tick_pending is pending


@pytest.mark.asyncio
async def test_dlq_retry_ticker_enqueues_one_tick_when_the_dlq_holds_fills(make_router, monkeypatch):
    router = make_router()
    router.running = True
    monkeypatch.setattr(fill_dlq_module, "_dlq", SimpleNamespace(count=3, needs_sync=False))
    sleeps = 0

    async def fake_sleep(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            router.running = False

    monkeypatch.setattr(router_module.asyncio, "sleep", fake_sleep)

    await router._periodic_dlq_retry_ticks()

    assert router.raw_queue.qsize() == 1
    assert router.raw_queue.get_nowait().topic == "_dlq_retry_tick"
    assert router._dlq_retry_tick_pending is True


@pytest.mark.asyncio
async def test_order_event_with_an_unmappable_record_is_published_but_not_queued_or_wal_written(
    make_router, monkeypatch
):
    monkeypatch.setattr(MAPPER_PATH, lambda *args, **kwargs: None)
    recorder_queue: asyncio.Queue = asyncio.Queue()
    router = make_router(recorder_queue=recorder_queue, symbol_metadata=object())
    event = _order_event()
    router.normalizer.normalize_order = lambda raw: event

    await _drive(router, _order())

    router.bus.publish_nowait.assert_called_once_with(event)
    assert recorder_queue.empty()
    router.metrics.exec_fill_data_loss_total.inc.assert_not_called()
    router.metrics.execution_router_errors_total.inc.assert_not_called()


@pytest.mark.asyncio
async def test_terminal_order_with_an_unusable_terminal_handler_is_published_and_the_loop_continues(make_router):
    router = make_router(terminal_handler=object())
    events = iter([_order_event(OrderStatus.CANCELLED, "O1"), _order_event(OrderStatus.FAILED, "O2")])
    router.normalizer.normalize_order = lambda raw: next(events)

    await _drive(router, _order(), _order())

    published = [call.args[0].order_id for call in router.bus.publish_nowait.call_args_list]
    assert published == ["O1", "O2"]
    router.metrics.execution_router_errors_total.inc.assert_not_called()


@pytest.mark.asyncio
async def test_terminal_state_method_returning_a_coroutine_is_scheduled_as_a_task(make_router):
    done = asyncio.Event()
    seen: list[tuple[str, str]] = []

    class Handler:
        async def on_terminal_state(self, strategy_id: str, order_id: str) -> None:
            seen.append((strategy_id, order_id))
            done.set()

    router = make_router(terminal_handler=Handler())
    router.normalizer.normalize_order = lambda raw: _order_event(OrderStatus.CANCELLED, "O9")

    await _drive(router, _order())
    await asyncio.wait_for(done.wait(), timeout=1.0)

    assert seen == [("S1", "O9")]


@pytest.mark.asyncio
async def test_falsy_normalizer_result_is_ignored_without_touching_positions(make_router):
    store = _position_store()
    router = make_router(position_store=store)
    _serve_fill(router, 0)

    await _drive(router, _deal())

    store.on_fill_async.assert_not_awaited()
    store.on_fill.assert_not_called()
    router.metrics.fill_normalization_failed_total.inc.assert_not_called()
    router.metrics.fills_total.inc.assert_not_called()
    assert router._events_since_dlq_retry == 1


@pytest.mark.asyncio
async def test_phantom_resolved_fill_is_applied_under_the_resolved_strategy_without_the_reconciled_counter(
    make_router, module_log_sink
):
    events = module_log_sink(router_module)
    store = _position_store()
    router = make_router(metrics=_stub_metrics("phantom_fill_reconciled_total"), position_store=store)
    router.set_phantom_resolver(lambda fill: "R47_MAKER_TMF")
    _serve_fill(router, _fill(strategy_id="UNKNOWN"))

    await _drive(router, _deal())

    applied = store.on_fill_async.await_args.args[0]
    assert applied.strategy_id == "R47_MAKER_TMF"
    router.metrics.orphaned_fill_total.inc.assert_not_called()
    names = [e["event"] for e in events]
    assert "orphaned_fill_phantom_reconciled" in names
    assert "phantom_resolver_error" not in names


@pytest.mark.asyncio
async def test_orphaned_fill_with_an_unmappable_record_goes_to_the_dlq_and_is_not_queued_for_recording(
    make_router, monkeypatch, dlq
):
    monkeypatch.setattr(MAPPER_PATH, lambda *args, **kwargs: None)
    recorder_queue: asyncio.Queue = asyncio.Queue()
    store = _position_store()
    router = make_router(position_store=store, recorder_queue=recorder_queue, symbol_metadata=object())
    _serve_fill(router, _fill(strategy_id="UNKNOWN"))

    await _drive(router, _deal())

    assert dlq.count == 1
    assert recorder_queue.empty()
    store.on_fill_async.assert_not_awaited()
    router.metrics.orphaned_fill_total.inc.assert_called_once_with()
    router.metrics.exec_fill_data_loss_total.inc.assert_not_called()
    router.metrics.execution_router_errors_total.inc.assert_not_called()


@pytest.mark.parametrize(
    ("created_ns", "observed"),
    [(9_500, 500), (10_500, None), (10_000, None)],
    ids=["positive_latency", "created_after_ingest", "zero_latency"],
)
@pytest.mark.asyncio
async def test_order_to_fill_latency_is_observed_only_when_positive(make_router, created_ns, observed):
    router = make_router(cmd_created_ns_map={"S1:1": created_ns})
    _serve_fill(router, _fill(client_order_id="S1:1", ingest_ts_ns=10_000))

    await _drive(router, _deal())

    histogram = router.metrics.e2e_order_latency_ns.observe
    if observed is None:
        histogram.assert_not_called()
    else:
        histogram.assert_called_once_with(observed)


@pytest.mark.asyncio
async def test_fill_is_stamped_with_the_trace_id_registered_for_its_order_key(make_router):
    store = _position_store()
    router = make_router(position_store=store, cmd_trace_id_map={"S1:1": "trace-abc"})
    _serve_fill(router, _fill(client_order_id="S1:1"))

    await _drive(router, _deal())

    assert store.on_fill_async.await_args.args[0].trace_id == "trace-abc"


@pytest.mark.asyncio
async def test_fill_keeps_an_empty_trace_id_when_no_trace_is_registered(make_router):
    store = _position_store()
    router = make_router(position_store=store, cmd_trace_id_map={"S1:other": "trace-abc"})
    _serve_fill(router, _fill(client_order_id="S1:1"))

    await _drive(router, _deal())

    assert store.on_fill_async.await_args.args[0].trace_id == ""


@pytest.mark.asyncio
async def test_realized_pnl_is_not_reported_to_a_risk_engine_that_has_no_notify_hook(make_router):
    store = _position_store(realized_pnl=500)
    router = make_router(position_store=store, risk_engine=SimpleNamespace())
    _serve_fill(router, _fill())

    await _drive(router, _deal())

    store.on_fill_async.assert_awaited_once()
    router.bus.publish_many_nowait.assert_called_once()
    router.metrics.execution_router_errors_total.inc.assert_not_called()


@pytest.mark.asyncio
async def test_realized_pnl_delta_is_reported_to_the_risk_engine_net_of_the_fill_fee(make_router):
    risk = SimpleNamespace(notify_fill_pnl=MagicMock())
    router = make_router(position_store=_position_store(realized_pnl=500), risk_engine=risk)
    _serve_fill(router, _fill(fee=120))

    await _drive(router, _deal())

    risk.notify_fill_pnl.assert_called_once_with("S1", 380)


@pytest.mark.asyncio
async def test_fill_with_an_unmappable_record_is_applied_and_published_but_not_queued(make_router, monkeypatch):
    monkeypatch.setattr(MAPPER_PATH, lambda *args, **kwargs: None)
    recorder_queue: asyncio.Queue = asyncio.Queue()
    store = _position_store()
    router = make_router(position_store=store, recorder_queue=recorder_queue, symbol_metadata=object())
    fill = _fill()
    _serve_fill(router, fill)

    await _drive(router, _deal())

    store.on_fill_async.assert_awaited_once_with(fill)
    router.bus.publish_many_nowait.assert_called_once()
    assert recorder_queue.empty()
    router.metrics.exec_fill_data_loss_total.inc.assert_not_called()
    router.metrics.execution_router_errors_total.inc.assert_not_called()
