"""A rejected WAL fallback must be visible to the execution operator."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter


@pytest.mark.asyncio
async def test_shutdown_waits_for_wal_write_started_before_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    started = asyncio.Event()
    release = asyncio.Event()
    writer = MagicMock()

    async def write(_topic, _rows):
        started.set()
        await release.wait()
        return True

    writer.write = write
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), wal_writer=writer)
    wal_task = router._wal_fallback_write("deal_normalization_failed", {"synthetic": True})
    await asyncio.wait_for(started.wait(), timeout=1)
    stop_task = asyncio.create_task(router.stop())
    try:
        next_turn = asyncio.Event()
        asyncio.get_running_loop().call_soon(next_turn.set)
        await next_turn.wait()
        assert not stop_task.done()
    finally:
        release.set()
        await asyncio.wait_for(stop_task, timeout=1)
        await wal_task


@pytest.mark.asyncio
async def test_shutdown_reports_preexisting_wal_write_at_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    started = asyncio.Event()
    release = asyncio.Event()
    writer = MagicMock()

    async def write(_topic, _rows):
        started.set()
        await release.wait()
        return True

    writer.write = write
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), wal_writer=writer)
    wal_task = router._wal_fallback_write("deal_normalization_failed", {"synthetic": True})
    await asyncio.wait_for(started.wait(), timeout=1)
    with patch("hft_platform.execution.router.logger") as logger:
        try:
            await router.stop(drain_timeout_s=0)
            logger.critical.assert_any_call("shutdown_drain_wal_unconfirmed", count=1)
        finally:
            release.set()
            await wal_task


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_wal_fallback_failed_result_increments_failure_metric(tmp_path, monkeypatch, cancelled):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    writer = MagicMock()
    writer.write = AsyncMock(side_effect=asyncio.CancelledError) if cancelled else AsyncMock(return_value=False)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), wal_writer=writer)
    router.metrics = MagicMock()
    notified = asyncio.Event()
    counter = router.metrics.recorder_exec_wal_fallback_failure_total.labels.return_value
    counter.inc.side_effect = notified.set

    router._wal_fallback_write("deal_normalization_failed", {"synthetic": True})

    await asyncio.wait_for(notified.wait(), timeout=1)
    router.metrics.recorder_exec_wal_fallback_failure_total.labels.assert_called_once_with(
        topic="deal_normalization_failed"
    )
    counter.inc.assert_called_once()


def test_wal_fallback_start_failure_increments_failure_metric(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    writer = MagicMock()
    writer.write.side_effect = RuntimeError("writer unavailable")
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), wal_writer=writer)
    router.metrics = MagicMock()

    router._wal_fallback_write("deal_normalization_failed", {"synthetic": True})

    router.metrics.recorder_exec_wal_fallback_failure_total.labels.assert_called_once_with(
        topic="deal_normalization_failed"
    )
    router.metrics.recorder_exec_wal_fallback_failure_total.labels.return_value.inc.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_waits_for_rejected_fill_wal_write(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    started = asyncio.Event()
    release = asyncio.Event()
    writer = MagicMock()
    calls = []

    async def write(_topic, rows):
        calls.append(rows)
        if len(calls) == 2:
            started.set()
        await release.wait()
        return True

    writer.write = write
    queue = asyncio.Queue()
    queue.put_nowait(RawExecEvent("deal", {"action": "invalid", "price": 100, "quantity": 1, "account_id": "test"}, 1))
    queue.put_nowait(RawExecEvent("deal", {"action": "unknown", "price": 100, "quantity": 1, "account_id": "test"}, 2))
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), wal_writer=writer)
    stop_task = asyncio.create_task(router.stop())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not stop_task.done()
        assert queue.empty()
    finally:
        release.set()
        await asyncio.wait_for(stop_task, timeout=1)


@pytest.mark.asyncio
async def test_shutdown_reports_unconfirmed_wal_at_drain_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    writer = MagicMock()

    async def write(_topic, _rows):
        started.set()
        await release.wait()
        finished.set()
        return True

    writer.write = write
    queue = asyncio.Queue()
    queue.put_nowait(RawExecEvent("deal", {"action": "invalid", "quantity": 1}, 1))
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), wal_writer=writer)
    with patch("hft_platform.execution.router.logger") as logger:
        try:
            await asyncio.wait_for(router.stop(drain_timeout_s=0.05), timeout=1)
            assert started.is_set()
            assert not finished.is_set()
            logger.critical.assert_any_call("shutdown_drain_wal_unconfirmed", count=1)
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=1)


@pytest.mark.asyncio
async def test_shutdown_waits_for_applied_fill_wal_write(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    started = asyncio.Event()
    release = asyncio.Event()
    writer = MagicMock()

    async def write(_topic, _rows):
        started.set()
        await release.wait()
        return True

    writer.write = write
    queue = asyncio.Queue()
    queue.put_nowait(
        RawExecEvent(
            "deal",
            {
                "ordno": "order",
                "code": "TEST",
                "action": "Buy",
                "price": 100,
                "quantity": 1,
                "account_id": "test",
                "custom_field": "strategy",
                "seqno": "fill",
                "ts": 1_700_000_000_000_000_000,
            },
            1,
        )
    )
    router = ExecutionRouter(MagicMock(), queue, {}, MagicMock(), MagicMock(), wal_writer=writer)
    router._maybe_persist_fill_dedup = MagicMock()
    stop_task = asyncio.create_task(router.stop())
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not stop_task.done()
    finally:
        release.set()
        await asyncio.wait_for(stop_task, timeout=1)
