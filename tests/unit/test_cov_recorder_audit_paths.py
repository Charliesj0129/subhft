"""AuditWriter overflow, cross-thread and shutdown fallbacks: audit rows are queued, spilled, counted or logged."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder import audit as audit_mod
from hft_platform.recorder.audit import AuditWriter, RecorderQueueAuditWriter

ORDERS = "audit.orders_log"
GUARDRAIL = "audit.guardrail_log"


@pytest.fixture(autouse=True)
def audit_env(monkeypatch):
    monkeypatch.setenv("HFT_AUDIT_OVERFLOW_SIZE", "1")
    monkeypatch.setenv("HFT_AUDIT_GUARDRAIL_OVERFLOW_SIZE", "1")


class HookedAuditWriter(AuditWriter):
    """AuditWriter without __slots__ restrictions so a test can replace a method on the instance."""


def broken_registry(monkeypatch) -> None:
    def broken() -> None:
        raise RuntimeError("registry down")

    monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))


def started_by_hand(writer: AuditWriter, queue_size: int = 1) -> AuditWriter:
    for table in writer._TABLE_NAMES:
        writer._queues[table] = asyncio.Queue(maxsize=queue_size)
    writer._queues_ready = True
    writer._loop = None
    return writer


def closed_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    loop.close()
    return loop


class TestNormalizeRow:
    def test_extras_that_cannot_be_serialised_leave_details_empty(self):
        cycle: list[Any] = []
        cycle.append(cycle)

        row = audit_mod._normalize_row(ORDERS, {"symbol": "TXFA6", "payload": cycle})

        assert row["details"] == ""
        assert row["symbol"] == "TXFA6"

    def test_extras_are_folded_into_details_as_compact_json(self):
        row = audit_mod._normalize_row(ORDERS, {"symbol": "TXFA6", "note": "x"})

        assert row["details"] == '{"note":"x"}'


class TestRecorderQueueAuditWriter:
    @pytest.mark.asyncio
    async def test_a_batch_is_forwarded_to_the_recorder_queue_as_a_copy(self):
        queue: asyncio.Queue = asyncio.Queue()
        sink = RecorderQueueAuditWriter(queue)
        rows = [{"order_id": "o-1"}]

        await sink.write(ORDERS, rows)
        rows.append({"order_id": "late"})

        assert queue.get_nowait() == {"topic": ORDERS, "data": [{"order_id": "o-1"}]}

    @pytest.mark.asyncio
    async def test_an_empty_batch_puts_nothing_on_the_queue(self):
        queue: asyncio.Queue = asyncio.Queue()

        await RecorderQueueAuditWriter(queue).write(ORDERS, [])

        assert queue.empty()


class TestStartDrain:
    @pytest.mark.asyncio
    async def test_pre_start_rows_spill_into_overflow_when_the_new_queue_is_full(self):
        writer = AuditWriter(queue_size=1)
        writer.log_order({"order_id": "o-1", "ts_ns": 1})
        writer.log_order({"order_id": "o-2", "ts_ns": 2})

        await writer.start()
        try:
            queue = writer._queues[ORDERS]
            assert queue.get_nowait()["order_id"] == "o-1"
            assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["o-2"]
        finally:
            await writer.stop()

    @pytest.mark.asyncio
    async def test_pre_start_rows_are_dropped_and_counted_when_queue_and_overflow_are_full(self):
        writer = AuditWriter(queue_size=1)
        writer._overflow[ORDERS].append({"order_id": "already-spilled"})
        writer._pre_start_buffer[ORDERS].extend([{"order_id": "o-1"}, {"order_id": "o-2"}])

        await writer.start()
        try:
            assert writer.dropped_counts[ORDERS] == 1
            assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["already-spilled"]
        finally:
            await writer.stop()


class TestPut:
    def test_a_cross_thread_caller_with_a_dead_loop_falls_back_to_the_overflow_deque(self, monkeypatch):
        broken_registry(monkeypatch)
        writer = started_by_hand(AuditWriter(queue_size=1))
        writer._loop = closed_loop()
        writer._loop_thread_id = -1

        writer._put(ORDERS, {"order_id": "o-1"})

        assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["o-1"]
        assert writer._cross_thread_count == 1

    def test_a_cross_thread_caller_with_a_dead_loop_and_a_full_overflow_is_counted_as_dropped(self):
        writer = started_by_hand(AuditWriter(queue_size=1))
        writer._loop = closed_loop()
        writer._loop_thread_id = -1
        writer._overflow[ORDERS].append({"order_id": "spilled"})

        writer._put(ORDERS, {"order_id": "o-2"})

        assert writer.dropped_counts[ORDERS] == 1

    def test_a_put_on_the_loop_thread_after_the_queues_vanished_is_counted_as_dropped(self):
        writer = started_by_hand(AuditWriter(queue_size=1))
        writer._queues[ORDERS] = None

        writer._do_put(ORDERS, {"order_id": "o-1"})

        assert writer.dropped_counts[ORDERS] == 1

    def test_a_row_spilled_to_overflow_survives_a_metrics_outage(self, monkeypatch):
        broken_registry(monkeypatch)
        writer = started_by_hand(AuditWriter(queue_size=1))

        writer._put(ORDERS, {"order_id": "o-1"})
        writer._put(ORDERS, {"order_id": "o-2"})

        assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["o-2"]

    def test_the_guardrail_table_drops_the_newest_row_to_keep_the_root_cause(self, monkeypatch):
        broken_registry(monkeypatch)
        writer = started_by_hand(AuditWriter(queue_size=1))
        for index in range(7):
            writer._put(GUARDRAIL, {"new_state": f"s{index}"})

        with capture_logs() as logs:
            writer._put(GUARDRAIL, {"new_state": "s7"})

        assert writer.dropped_counts[GUARDRAIL] == 6
        assert writer._queues[GUARDRAIL].get_nowait()["new_state"] == "s0"
        assert [row["new_state"] for row in writer._overflow[GUARDRAIL]] == ["s1"]
        assert logs == []

    def test_the_first_guardrail_drops_are_logged_loudly(self):
        writer = started_by_hand(AuditWriter(queue_size=1))
        for index in range(2):
            writer._put(GUARDRAIL, {"new_state": f"s{index}"})

        with capture_logs() as logs:
            writer._put(GUARDRAIL, {"new_state": "s2"})

        assert [e["event"] for e in logs] == ["Audit guardrail overflow exhausted (sticky-first), dropping NEWEST"]

    def test_a_non_guardrail_table_hard_drops_when_queue_and_overflow_are_full(self, monkeypatch):
        broken_registry(monkeypatch)
        writer = started_by_hand(AuditWriter(queue_size=1))
        for index in range(2):
            writer._put(ORDERS, {"order_id": f"o-{index}"})

        with capture_logs() as quiet:
            for index in range(2, 6):
                writer._put(ORDERS, {"order_id": f"o-{index}"})

        assert writer.dropped_counts[ORDERS] == 4
        assert [e["event"] for e in quiet] == ["Audit overflow exhausted, dropping event"] * 3

    def test_a_cross_thread_put_is_applied_on_the_loop_thread(self):
        async def main() -> AuditWriter:
            writer = AuditWriter(queue_size=4)
            await writer.start()
            thread = threading.Thread(target=writer.log_order, args=({"order_id": "from-thread"},))
            thread.start()
            thread.join()
            await asyncio.sleep(0.05)
            await writer.stop()
            return writer

        writer = asyncio.run(main())

        assert writer._cross_thread_count == 1


class TestFlushLoop:
    @pytest.mark.asyncio
    async def test_a_flush_loop_without_a_queue_reports_and_returns(self):
        writer = AuditWriter(queue_size=1)

        with capture_logs() as logs:
            await writer._flush_loop(ORDERS)

        assert [e["event"] for e in logs] == ["audit_flush_loop_no_queue"]

    @pytest.mark.asyncio
    async def test_overflow_rows_return_to_the_queue_after_a_flush_frees_space(self):
        writer = started_by_hand(HookedAuditWriter(queue_size=2), queue_size=2)
        writer._flush_interval_ms = 1
        writer._running = True
        writer._overflow[ORDERS].append({"order_id": "spilled"})
        flushed: list[list[dict]] = []

        async def flush(table: str, batch: list[dict]) -> None:
            flushed.append(list(batch))
            writer._running = False

        writer._flush_batch = flush
        writer._queues[ORDERS].put_nowait({"order_id": "first"})

        await writer._flush_loop(ORDERS)

        assert flushed == [[{"order_id": "first"}]]
        assert [row["order_id"] for row in writer._overflow[ORDERS]] == []
        assert writer._queues[ORDERS].get_nowait() == {"order_id": "spilled"}

    @pytest.mark.asyncio
    async def test_overflow_stays_buffered_while_the_queue_is_still_full(self):
        writer = started_by_hand(HookedAuditWriter(queue_size=1), queue_size=1)
        writer._flush_interval_ms = 1
        writer._running = True
        writer._overflow[ORDERS].append({"order_id": "spilled"})

        async def flush(table: str, batch: list[dict]) -> None:
            writer._running = False
            writer._queues[ORDERS].put_nowait({"order_id": "refill"})

        writer._flush_batch = flush
        writer._queues[ORDERS].put_nowait({"order_id": "first"})

        await writer._flush_loop(ORDERS)

        assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["spilled"]

    @pytest.mark.asyncio
    async def test_a_queue_cleared_mid_loop_abandons_the_overflow_drain_and_counts_the_loss(self, monkeypatch):
        writer = started_by_hand(HookedAuditWriter(queue_size=2), queue_size=2)
        writer._flush_interval_ms = 1
        writer._running = True
        writer._overflow[ORDERS].append({"order_id": "spilled"})
        broken_registry(monkeypatch)

        async def flush(table: str, batch: list[dict]) -> None:
            writer._running = False
            writer._queues[ORDERS] = None

        writer._flush_batch = flush
        queue = writer._queues[ORDERS]
        queue.put_nowait({"order_id": "first"})
        writer._queues[ORDERS] = queue

        await writer._flush_loop(ORDERS)

        assert [row["order_id"] for row in writer._overflow[ORDERS]] == ["spilled"]

    @pytest.mark.asyncio
    async def test_a_batch_never_grows_past_the_flush_limit(self):
        writer = started_by_hand(HookedAuditWriter(queue_size=4), queue_size=4)
        writer._flush_interval_ms = 1
        writer._flush_limit = 1
        writer._running = True
        flushed: list[list[dict]] = []

        async def flush(table: str, batch: list[dict]) -> None:
            flushed.append(list(batch))
            writer._running = False

        writer._flush_batch = flush
        for index in range(3):
            writer._queues[ORDERS].put_nowait({"order_id": f"o-{index}"})

        await writer._flush_loop(ORDERS)

        assert flushed == [[{"order_id": "o-0"}]]
        assert writer._queues[ORDERS].qsize() == 2

    @pytest.mark.asyncio
    async def test_a_failing_flush_is_logged_and_the_loop_survives(self):
        writer = started_by_hand(HookedAuditWriter(queue_size=2), queue_size=2)
        writer._flush_interval_ms = 1
        writer._running = True

        async def flush(table: str, batch: list[dict]) -> None:
            writer._running = False
            raise OSError("disk gone")

        writer._flush_batch = flush
        writer._queues[ORDERS].put_nowait({"order_id": "first"})

        with capture_logs() as logs:
            await writer._flush_loop(ORDERS)

        failed = [e for e in logs if e["event"] == "Audit flush error"]
        assert [(e["error"], e["batch_size"]) for e in failed] == [("disk gone", 1)]


class TestDrainAndFlushBatch:
    @pytest.mark.asyncio
    async def test_a_queue_that_empties_under_the_drain_ends_it_without_error(self):
        writer = AuditWriter(queue_size=1)

        class RacyQueue:
            def empty(self) -> bool:
                return False

            def get_nowait(self) -> Any:
                raise asyncio.QueueEmpty

        writer._queues[ORDERS] = RacyQueue()

        await writer._drain(ORDERS)

        assert writer.dropped_counts[ORDERS] == 0

    @pytest.mark.asyncio
    async def test_flushing_nothing_does_not_touch_the_writer(self):
        sink = SimpleNamespace(write=AsyncMock())
        writer = AuditWriter(queue_size=1, writer=sink)

        await writer._flush_batch(ORDERS, [])

        sink.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_persist_falls_back_to_the_log_even_when_the_failure_metric_is_down(self, monkeypatch):
        broken_registry(monkeypatch)
        sink = SimpleNamespace(write=AsyncMock(side_effect=ConnectionError("ch down")))
        writer = AuditWriter(queue_size=1, writer=sink)

        with capture_logs() as logs:
            await writer._flush_batch(ORDERS, [{"order_id": "o-1", "event": "reserved"}])

        events = [e["event"] for e in logs]
        assert events == ["Audit ClickHouse write failed, falling back to structlog", "audit_fallback"]
        assert logs[1]["row_event"] == "reserved"
