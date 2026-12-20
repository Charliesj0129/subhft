"""A flush that failed must leave exactly one replayable copy of each row.

The WAL batch writer retains rows after a failed flush and reports
``WAL_RETAINED``; the batcher must not also publish an emergency copy of the
same rows. An emergency file whose directory sync failed is already visible to
replay, so the batcher must not retry those rows either.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.recorder import batcher as batcher_module
from hft_platform.recorder.batcher import Batcher, GlobalMemoryGuard
from hft_platform.recorder.writer import DataWriter
from tests.unit.wal_timer_guard import guard_wal_timer_threads


@pytest.fixture(autouse=True)
def _wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.fixture(autouse=True)
def _single_row_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    GlobalMemoryGuard.reset()
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "1")
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "999999")


def _replayable_ids(directory: Path) -> list[int]:
    ids: list[int] = []
    for path in sorted(directory.glob("*.jsonl")):
        for line in path.read_text().splitlines():
            record = json.loads(line)
            if "__wal_table__" not in record:
                ids.append(record["id"])
    return sorted(ids)


def _emergency_files(directory: Path) -> list[Path]:
    return sorted(directory.glob("emergency_*.jsonl"))


def _fail_directory_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("injected directory sync failure")
        real_fsync(fd)

    monkeypatch.setattr("hft_platform.recorder.batcher.os.fsync", fsync)


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", ["1", "0"])
@pytest.mark.parametrize("stage", ["write", "publish", "directory_sync"])
async def test_retained_batch_flush_failure_writes_no_emergency_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, columnar: str, stage: str
) -> None:
    monkeypatch.setenv("HFT_BATCHER_COLUMNAR", columnar)
    writer = DataWriter(wal_dir=str(tmp_path))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    wal = writer._get_wal_batch_writer()
    failures = {
        "write": patch.object(wal, "_write_batch_sync", side_effect=OSError("injected write failure")),
        "publish": patch("hft_platform.recorder.wal.os.link", side_effect=OSError("injected publish failure")),
        "directory_sync": patch.object(wal, "_maybe_fsync_dir", side_effect=OSError("injected directory sync")),
    }
    try:
        with failures[stage]:
            await batcher.add({"id": 1, "ts": 1})
        assert _emergency_files(tmp_path) == []
        assert batcher._active.row_count == 0
        assert await wal.flush()
        assert _replayable_ids(tmp_path) == [1]
    finally:
        await writer.shutdown()


@pytest.mark.asyncio
async def test_rows_arriving_while_admission_is_stopped_are_retained_not_dumped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = DataWriter(wal_dir=str(tmp_path))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    wal = writer._get_wal_batch_writer()
    try:
        with patch.object(wal, "_write_batch_sync", side_effect=OSError("injected write failure")):
            await batcher.add({"id": 1, "ts": 1})
            await batcher.add({"id": 2, "ts": 2})
        assert _emergency_files(tmp_path) == []
        assert wal._buffer_rows == 2
        assert await wal.flush()
        assert _replayable_ids(tmp_path) == [1, 2]
    finally:
        await writer.shutdown()


@pytest.mark.asyncio
async def test_rows_refused_by_a_full_failing_wal_buffer_get_one_emergency_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = DataWriter(wal_dir=str(tmp_path))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    wal = writer._get_wal_batch_writer()
    wal._failure_max_rows = 1
    try:
        with patch.object(wal, "_write_batch_sync", side_effect=OSError("injected write failure")):
            await batcher.add({"id": 1, "ts": 1})
            await batcher.add({"id": 2, "ts": 2})
        assert len(_emergency_files(tmp_path)) == 1
        assert wal._buffer_rows == 1
        assert await wal.flush()
        assert _replayable_ids(tmp_path) == [1, 2]
    finally:
        await writer.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["directory_sync", "temporary_unlink"])
async def test_emergency_file_visible_after_failed_finish_is_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    writer = MagicMock()
    writer.write_columnar = AsyncMock(side_effect=ConnectionError("clickhouse down"))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    batcher._health_tracker = MagicMock()
    if failure == "directory_sync":
        _fail_directory_sync(monkeypatch)
    else:
        real_unlink = os.unlink

        def unlink(path: str, *args: object, **kwargs: object) -> None:
            if str(path).endswith(".tmp"):
                raise OSError("injected temporary unlink failure")
            real_unlink(path, *args, **kwargs)

        monkeypatch.setattr("hft_platform.recorder.batcher.os.unlink", unlink)
    await batcher.add({"id": 1, "ts": 1})
    assert _replayable_ids(tmp_path) == [1]
    assert batcher._active.row_count == 0
    assert batcher._standby.row_count == 0
    batcher._health_tracker.record_event.assert_called_once()
    assert batcher._health_tracker.record_event.call_args.args[0] == "wal_failure"


def test_emergency_dump_reports_a_visible_file_with_failed_directory_sync_distinctly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batcher = Batcher("hft.orders", flush_limit=1, writer=None)
    batcher._active.append_row({"id": 1, "ts": 1})
    _fail_directory_sync(monkeypatch)
    result = batcher._wal_emergency_dump(batcher._active)
    assert result is batcher_module.EMERGENCY_PUBLISHED_UNSYNCED
    assert not result
    assert _replayable_ids(tmp_path) == [1]


@pytest.mark.asyncio
async def test_emergency_dump_failing_before_publication_still_reinjects_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = MagicMock()
    writer.write_columnar = AsyncMock(side_effect=ConnectionError("clickhouse down"))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("injected file sync failure")
        real_fsync(fd)

    monkeypatch.setattr("hft_platform.recorder.batcher.os.fsync", fsync)
    await batcher.add({"id": 1, "ts": 1})
    assert _replayable_ids(tmp_path) == []
    assert batcher._active.row_count == 1


@pytest.mark.asyncio
async def test_emergency_fsync_does_not_run_on_the_event_loop(tmp_path, monkeypatch):
    import threading

    writer = MagicMock()
    writer.write_columnar = AsyncMock(side_effect=ConnectionError("synthetic"))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    calls = []
    fsync = os.fsync

    def capture(fd):
        calls.append(threading.get_ident())
        fsync(fd)

    monkeypatch.setattr(os, "fsync", capture)
    await batcher.add({"id": 1, "ts": 1})
    assert _replayable_ids(tmp_path) == [1]
    assert len(calls) >= 2 and threading.get_ident() not in calls


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [True, False])
async def test_repeated_cancellation_waits_for_emergency_publication(tmp_path, monkeypatch, published):
    import asyncio
    import threading

    writer = MagicMock()
    writer.write_columnar = AsyncMock(side_effect=ConnectionError("synthetic"))
    batcher = Batcher("hft.orders", flush_limit=1, writer=writer)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    dump = Batcher._wal_emergency_dump

    def blocked_dump(self, buf):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return dump(self, buf) if published else False

    monkeypatch.setattr(Batcher, "_wal_emergency_dump", blocked_dump)
    task = asyncio.create_task(batcher.add({"id": 1, "ts": 1}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert batcher._standby.row_count == 0
    assert batcher._active.row_count == int(not published)
    assert _replayable_ids(tmp_path) == ([1] if published else [])
