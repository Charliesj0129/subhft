"""A failed metric or ambiguous numeric value must never change booked lots."""

import asyncio
import json
from dataclasses import asdict
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.observability.metrics import MetricsRegistry


def _deal(**changes):
    data = dict(
        code="TEST",
        ordno="order",
        action="Buy",
        quantity=1,
        price=100,
        account_id="synthetic",
        custom_field="strategy",
        ts=1_700_000_000_000_000_000,
    )
    return RawExecEvent("deal", {**data, **changes}, 1)


@pytest.mark.parametrize(
    "field,value",
    [
        ("quantity", True),
        ("quantity", 1.5),
        ("quantity", 1 << 63),
        ("quantity", "9" * 20),
        ("price", True),
        ("price", -1),
        ("price", 1 << 63),
        ("price", "NaN"),
        ("price", "invalid"),
        ("ts", 1 << 63),
        ("ts", True),
        ("action", -1.0),
    ],
)
def test_malformed_callback_cannot_become_a_fill(field, value):
    assert ExecutionNormalizer().normalize_fill(_deal(**{field: value})) is None


@pytest.mark.parametrize("qty", [1, "1", " 1 "])
def test_whole_lot_callback_preserves_units(qty):
    fill = ExecutionNormalizer().normalize_fill(_deal(quantity=qty))
    assert fill is not None and fill.qty == 1 and fill.price == 1_000_000


@pytest.mark.parametrize(
    "key,value",
    [
        ("qty", 1.5),
        ("qty", True),
        ("qty", 0),
        ("qty", 1 << 63),
        ("side", False),
        ("side", 1.0),
        ("price", -1),
        ("price", "100"),
        ("fee", 1.5),
        ("tax", True),
        ("match_ts_ns", 1 << 63),
        ("ingest_ts_ns", -1),
        ("account_id", None),
        ("order_id", 42),
        ("symbol", ""),
    ],
)
def test_invalid_persisted_fill_stays_available_but_never_retries(tmp_path, key, value):
    path = tmp_path / "dlq"
    row = asdict(ExecutionNormalizer().normalize_fill(_deal()))
    row[key] = value
    raw = json.dumps(row).encode() + b"\n"
    path.write_bytes(raw)
    dlq = OrphanedFillDLQ(persist_path=str(path))
    assert dlq.load() == (0, 1)
    assert dlq.retry(lambda _: "strategy") == ([], [])
    assert dlq.persist() == (0, 1)
    assert path.read_bytes() == raw


def test_overflow_metrics_failure_keeps_both_fills(tmp_path, monkeypatch):
    first = ExecutionNormalizer().normalize_fill(_deal(ordno="a"))
    second = ExecutionNormalizer().normalize_fill(_deal(ordno="b"))
    registry = MagicMock()
    registry.fill_dlq_overflow_total.inc.side_effect = RuntimeError("metric offline")
    monkeypatch.setattr(MetricsRegistry, "get", lambda: registry)
    path = tmp_path / "dlq"
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(path))
    dlq.add(first)
    dlq.add(second)
    assert dlq.persist() == (2, 0)
    after = OrphanedFillDLQ(persist_path=str(path))
    assert after.load() == (2, 0)
    assert after.drain() == [first, second]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "counter", "labels", "heartbeat", "histogram", "healthy"])
async def test_metric_faults_do_not_interrupt_fill_application_or_wal(fault, monkeypatch):
    registry = MagicMock()
    if fault == "counter":
        registry.fills_total.inc.side_effect = RuntimeError("counter")
    elif fault == "labels":
        registry.execution_events_total.labels.side_effect = RuntimeError("labels")
    elif fault == "heartbeat":
        registry.execution_router_heartbeat_ts.set.side_effect = RuntimeError("heartbeat")
    elif fault == "histogram":
        registry.execution_router_lag_ns.observe.side_effect = RuntimeError("histogram")
    monkeypatch.setattr(MetricsRegistry, "get", lambda: None if fault == "missing" else registry)

    class Once(asyncio.Queue):
        def task_done(self):
            super().task_done()
            router.running = False

    queue = Once()
    queue.put_nowait(_deal())
    store = MagicMock()
    store.on_fill_async = AsyncMock()
    wal = MagicMock()
    wal.write = AsyncMock(return_value=True)
    router = ExecutionRouter(MagicMock(), queue, {}, store, MagicMock(), wal_writer=wal)
    await router._run_router_loop()
    store.on_fill_async.assert_awaited_once()
    if fault == "healthy":
        registry.fills_total.inc.assert_called_once()
    registry.recorder_exec_wal_fallback_total.labels.side_effect = RuntimeError("counter")
    task = router._wal_fallback_write("fills", {"test": 1})
    assert task is not None
    await task
    wal.write.assert_any_await("fills", [{"test": 1}])
    await router.flush_fill_dedup()


def test_non_enum_side_fails_even_when_the_value_is_numeric():
    from hft_platform.execution.fill_validation import validate_fill

    fill = ExecutionNormalizer().normalize_fill(_deal())
    fill.side = 0
    with pytest.raises(ValueError, match="side"):
        validate_fill(fill)


def test_telemetry_does_not_suppress_cancellation():
    from hft_platform.observability.metric_write import metric_write

    with pytest.raises(asyncio.CancelledError), metric_write:
        raise asyncio.CancelledError


@pytest.mark.parametrize("field", ["quantity", "deal_quantity"])
@pytest.mark.parametrize("value", [True, False, 1.5, -1, 1 << 63, "1.5", "1_0", "not-a-number", float("inf")])
def test_malformed_order_quantity_never_reaches_terminal_handlers(field, value):
    order = {"quantity": 3, "deal_quantity": 1, field: value}
    raw = RawExecEvent("order", {"status": {"status": "Cancelled"}, "order": order}, 1)
    assert ExecutionNormalizer().normalize_order(raw) is None


def test_whole_order_quantities_preserve_exact_remaining_lots():
    order = {"quantity": " 003 ", "deal_quantity": "1"}
    raw = RawExecEvent("order", {"status": {"status": "Cancelled"}, "order": order}, 1)
    event = ExecutionNormalizer().normalize_order(raw)
    assert event is not None
    assert (event.submitted_qty, event.filled_qty, event.remaining_qty) == (3, 1, 2)


@pytest.mark.parametrize("fallback,expected", [(None, "UNKNOWN"), ("owner", "owner")])
def test_failed_strategy_resolver_never_invents_attribution(fallback, expected):
    def unavailable(raw):
        raise ValueError("synthetic resolver error")

    normalizer = ExecutionNormalizer(strategy_id_resolvers=[unavailable, lambda _: fallback])
    event = normalizer.normalize_fill(_deal())
    assert event is not None and event.strategy_id == expected
