"""Batcher and GlobalMemoryGuard: budget eviction, backpressure policies and double-fault handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder.batcher import (
    EMERGENCY_PUBLISHED_UNSYNCED,
    BackpressurePolicy,
    Batcher,
    ColumnarBuffer,
    GlobalMemoryGuard,
)


@pytest.fixture(autouse=True)
def batcher_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    for name in ("HFT_BATCHER_COLUMNAR", "HFT_BATCHER_SCHEMA_EXTRACT", "HFT_BATCHER_REINJECT_MAX"):
        monkeypatch.delenv(name, raising=False)


class Tracker:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[tuple[str, dict]] = []
        self.fail = fail

    def record_event(self, name: str, **fields: Any) -> None:
        if self.fail:
            raise RuntimeError("tracker closed")
        self.events.append((name, fields))


def make_writer() -> SimpleNamespace:
    return SimpleNamespace(write_columnar=AsyncMock(), write=AsyncMock())


def fill(batcher: Batcher, count: int) -> None:
    for index in range(count):
        batcher._active.append_row({"n": index})


class TestGlobalMemoryGuard:
    def test_a_guard_created_by_a_racing_thread_is_the_one_returned(self, monkeypatch):
        sentinel = object()

        class RacingLock:
            def __enter__(self) -> "RacingLock":
                GlobalMemoryGuard._instance = sentinel
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

        monkeypatch.setattr(GlobalMemoryGuard, "_instance", None)
        monkeypatch.setattr(GlobalMemoryGuard, "_lock", RacingLock())

        assert GlobalMemoryGuard.get() is sentinel

    def test_removing_no_rows_leaves_the_total_alone(self):
        guard = GlobalMemoryGuard(100)
        guard.note_rows_added(7)

        guard.note_rows_removed(0)
        guard.note_rows_removed(-3)

        assert guard.total_rows == 7

    def test_an_over_budget_request_evicts_only_populated_lower_priority_batchers(self):
        tracker = Tracker()
        guard = GlobalMemoryGuard(10)
        guard.set_health_tracker(tracker)
        empty = Batcher("hft.latency_spans", memory_guard=guard)
        busy = Batcher("hft.logs", memory_guard=guard)
        fill(busy, 2)
        guard.register(empty)
        guard.register(busy)
        guard._total_rows = 9

        with capture_logs() as logs:
            allowed = guard.check_budget("hft.fills", 5)

        assert allowed == 3
        assert busy._pending_eviction_count == 2
        assert busy.dropped_count == 2
        assert empty._pending_eviction_count == 0
        assert tracker.events == [("drop", {"table": "hft.logs", "count": 2})]
        assert [e["table"] for e in logs] == ["hft.logs"]

    def test_eviction_is_not_reported_to_a_health_tracker_that_is_absent(self):
        guard = GlobalMemoryGuard(10)
        busy = Batcher("hft.logs", memory_guard=guard)
        fill(busy, 2)
        guard.register(busy)
        guard._total_rows = 9

        assert guard.check_budget("hft.fills", 5) == 3
        assert busy._pending_eviction_count == 2


class TestRowExtraction:
    def test_a_buffer_built_after_construction_carries_the_extractor_schema(self):
        batcher = Batcher("hft.market_data", extractor=lambda row: [1, 2], extractor_columns=["a", "b"])

        buffer = batcher._new_buffer()
        buffer.append_values([1, 2])

        assert buffer.to_row_dicts() == [{"a": 1, "b": 2}]

    def test_an_extractor_that_declines_a_row_falls_back_to_generic_serialisation(self):
        batcher = Batcher("hft.market_data", extractor=lambda row: None)

        assert batcher._extract_row({"price": 5}) == {"price": 5}

    def test_an_extractor_that_raises_falls_back_to_generic_serialisation(self):
        def broken(row: Any) -> Any:
            raise ValueError("bad row shape")

        batcher = Batcher("hft.market_data", extractor=broken)

        assert batcher._extract_row({"price": 5}) == {"price": 5}

    def test_extracted_data_of_an_unknown_shape_is_not_buffered(self):
        batcher = Batcher("hft.market_data")

        batcher._add_to_active("neither a dict nor a list")

        assert batcher._active.row_count == 0

    def test_pending_eviction_never_removes_more_than_the_buffer_holds(self):
        batcher = Batcher("hft.market_data")
        fill(batcher, 3)
        batcher._pending_eviction_count = 5

        batcher._apply_pending_eviction_locked()

        assert batcher._active.row_count == 0
        assert batcher._pending_eviction_count == 0

    def test_pending_eviction_with_nothing_buffered_is_cleared_without_dropping(self):
        batcher = Batcher("hft.market_data")
        batcher._pending_eviction_count = 4

        batcher._apply_pending_eviction_locked()

        assert batcher._pending_eviction_count == 0
        assert batcher._active.row_count == 0

    def test_pending_eviction_drops_the_oldest_rows_first(self):
        batcher = Batcher("hft.market_data")
        fill(batcher, 3)
        batcher._pending_eviction_count = 2

        batcher._apply_pending_eviction_locked()

        assert batcher._active.to_row_dicts() == [{"n": 2}]


class TestAddMany:
    @pytest.mark.asyncio
    async def test_a_batch_where_no_row_can_be_extracted_adds_nothing(self):
        batcher = Batcher("hft.market_data")
        batcher._extract_row = lambda row: None

        await batcher.add_many([1, 2, 3])

        assert batcher._active.row_count == 0
        assert batcher.total_count == 0

    @pytest.mark.asyncio
    async def test_an_empty_batch_adds_nothing(self):
        batcher = Batcher("hft.market_data")

        await batcher.add_many([])

        assert batcher._active.row_count == 0

    @pytest.mark.asyncio
    async def test_a_partial_budget_admits_only_the_allowed_rows_and_counts_the_rest_as_dropped(self):
        guard = SimpleNamespace(check_budget=lambda table, count: 1, note_rows_added=MagicMock())
        batcher = Batcher("hft.market_data", memory_guard=guard)

        await batcher.add_many([{"n": 1}, {"n": 2}, {"n": 3}])

        assert batcher._active.to_row_dicts() == [{"n": 1}]
        assert batcher.dropped_count == 2
        guard.note_rows_added.assert_called_once_with(1)

    @pytest.mark.asyncio
    async def test_a_zero_budget_drops_the_whole_batch(self):
        guard = SimpleNamespace(check_budget=lambda table, count: 0, note_rows_added=MagicMock())
        batcher = Batcher("hft.market_data", memory_guard=guard)

        await batcher.add_many([{"n": 1}, {"n": 2}])

        assert batcher._active.row_count == 0
        assert batcher.dropped_count == 2
        guard.note_rows_added.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_full_buffer_rejects_a_whole_batch_under_drop_newest_and_counts_it(self):
        batcher = Batcher(
            "hft.market_data", max_buffer_size=3, flush_limit=100, backpressure_policy=BackpressurePolicy.DROP_NEWEST
        )
        await batcher.add_many([{"n": i} for i in range(3)])

        await batcher.add_many([{"n": 3}, {"n": 4}])

        assert batcher._active.to_row_dicts() == [{"n": 0}, {"n": 1}, {"n": 2}]
        assert batcher.dropped_count == 2

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="add_many truncates a batch larger than the free space without counting the rows it discards",
    )
    @pytest.mark.asyncio
    async def test_a_batch_larger_than_the_free_space_counts_the_rows_it_discards(self):
        batcher = Batcher(
            "hft.market_data", max_buffer_size=3, flush_limit=100, backpressure_policy=BackpressurePolicy.DROP_NEWEST
        )

        await batcher.add_many([{"n": i} for i in range(5)])

        assert batcher._active.row_count == 3
        assert batcher.dropped_count == 2

    @pytest.mark.asyncio
    async def test_a_full_buffer_discards_its_oldest_rows_for_a_batch_under_drop_oldest(self):
        guard = GlobalMemoryGuard(1000)
        batcher = Batcher(
            "hft.market_data",
            max_buffer_size=3,
            flush_limit=100,
            backpressure_policy=BackpressurePolicy.DROP_OLDEST,
            memory_guard=guard,
        )
        guard.register(batcher)
        await batcher.add_many([{"n": 0}, {"n": 1}, {"n": 2}])

        await batcher.add_many([{"n": 3}, {"n": 4}])

        assert batcher._active.to_row_dicts() == [{"n": 2}, {"n": 3}, {"n": 4}]
        assert batcher.dropped_count == 2
        assert guard.total_rows == 3


class TestBackpressure:
    def test_below_capacity_there_is_nothing_to_relieve(self):
        batcher = Batcher("hft.market_data", max_buffer_size=5)
        fill(batcher, 2)

        batcher._apply_backpressure_locked(3)

        assert batcher._active.row_count == 2
        assert batcher.dropped_count == 0

    @pytest.mark.parametrize(
        ("policy", "expected_rows"),
        [
            (BackpressurePolicy.DROP_OLDEST, [{"n": 1}, {"n": 2}]),
            (BackpressurePolicy.DROP_NEWEST, [{"n": 0}, {"n": 1}, {"n": 2}]),
        ],
    )
    def test_every_thousandth_drop_is_warned_about(self, policy, expected_rows):
        batcher = Batcher("hft.market_data", max_buffer_size=3, backpressure_policy=policy)
        fill(batcher, 3)
        batcher.dropped_count = 999

        with capture_logs() as logs:
            batcher._apply_backpressure_locked(1)

        assert batcher.dropped_count == 1000
        assert [e["event"] for e in logs if e["log_level"] == "warning"] == [
            "Backpressure: dropped oldest rows"
            if policy == BackpressurePolicy.DROP_OLDEST
            else "Backpressure: rejecting new rows"
        ]
        assert batcher._active.to_row_dicts() == expected_rows


class TestUnknownPolicy:
    def test_an_unrecognised_policy_relieves_nothing(self):
        batcher = Batcher("hft.market_data", max_buffer_size=3, backpressure_policy="unknown")
        fill(batcher, 3)

        batcher._apply_backpressure_locked(1)

        assert batcher._active.row_count == 3
        assert batcher.dropped_count == 0


class TestFlushFailures:
    @pytest.mark.asyncio
    async def test_a_published_but_unsynced_emergency_file_is_reported_even_if_the_tracker_fails(self):
        batcher = Batcher("hft.market_data", health_tracker=Tracker(fail=True))
        batcher._wal_emergency_dump = lambda buf: EMERGENCY_PUBLISHED_UNSYNCED
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        with capture_logs() as logs:
            assert await batcher._publish_or_reinject(buffer) is True

        assert [e["event"] for e in logs] == ["operation_fallback"]

    @pytest.mark.asyncio
    async def test_a_published_but_unsynced_emergency_file_needs_no_tracker(self):
        batcher = Batcher("hft.market_data", health_tracker=None)
        batcher._wal_emergency_dump = lambda buf: EMERGENCY_PUBLISHED_UNSYNCED
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        assert await batcher._publish_or_reinject(buffer) is True

    @pytest.mark.asyncio
    async def test_a_write_timeout_that_cannot_be_settled_keeps_the_buffer_for_a_retry(self):
        writer = make_writer()
        writer.write_columnar.side_effect = asyncio.TimeoutError()
        batcher = Batcher("hft.market_data", writer=writer)
        batcher._settle_failed_flush = AsyncMock(return_value=False)
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        await batcher._write_flush_buffer(buffer)

        batcher._settle_failed_flush.assert_awaited_once_with(buffer)
        assert buffer.row_count == 1

    @pytest.mark.asyncio
    async def test_a_connection_error_that_cannot_be_settled_keeps_the_buffer_for_a_retry(self):
        writer = make_writer()
        writer.write_columnar.side_effect = ConnectionError("reset by peer")
        batcher = Batcher("hft.market_data", writer=writer)
        batcher._settle_failed_flush = AsyncMock(return_value=False)
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        await batcher._write_flush_buffer(buffer)

        assert buffer.row_count == 1

    @pytest.mark.asyncio
    async def test_an_unexpected_write_error_that_cannot_be_settled_keeps_the_buffer_for_a_retry(self):
        writer = make_writer()
        writer.write_columnar.side_effect = RuntimeError("driver crashed")
        batcher = Batcher("hft.market_data", writer=writer)
        batcher._settle_failed_flush = AsyncMock(return_value=False)
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        await batcher._write_flush_buffer(buffer)

        assert buffer.row_count == 1

    @pytest.mark.asyncio
    async def test_an_empty_buffer_is_never_sent_to_the_writer(self):
        writer = make_writer()
        batcher = Batcher("hft.market_data", writer=writer)

        await batcher._write_flush_buffer(ColumnarBuffer("hft.market_data"))

        writer.write_columnar.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_empty_buffer_is_never_sent_to_the_row_writer(self, monkeypatch):
        monkeypatch.setenv("HFT_BATCHER_COLUMNAR", "0")
        writer = make_writer()
        batcher = Batcher("hft.market_data", writer=writer)

        await batcher._write_flush_buffer(ColumnarBuffer("hft.market_data"))

        writer.write.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_reinject_breaker_drops_rows_even_when_metrics_and_tracker_fail(self, monkeypatch):
        def broken() -> None:
            raise RuntimeError("registry down")

        monkeypatch.setattr(MetricsRegistry, "get", staticmethod(broken))
        batcher = Batcher("hft.market_data", health_tracker=Tracker(fail=True))
        batcher._reinject_consecutive_failures = batcher._reinject_max_failures
        buffer = ColumnarBuffer("hft.market_data")
        buffer.append_row({"n": 1})

        with capture_logs() as logs:
            await batcher._reinject_failed_buffer(buffer)

        assert [e["event"] for e in logs] == ["reinject_circuit_breaker_open"]
        assert batcher._active.row_count == 0
