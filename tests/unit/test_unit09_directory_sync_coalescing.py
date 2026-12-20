"""A coalesced directory sync is deferred, never dropped.

``HFT_WAL_DIR_FSYNC_MIN_MS`` lets a writer skip a directory sync that follows
another one closely. The skipped sync is still owed for the file that was just
published: it must be completed once the window has passed, by the next write,
the background timer or the final flush, and must never be reported as done
while it has not run.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hft_platform.recorder.wal import WALBatchWriter, WALWriter
from hft_platform.recorder.writer import DataWriter
from tests.unit.wal_timer_guard import guard_wal_timer_threads

WINDOW_MS = 60000.0
WINDOW_PASSED_S = 120.0


@pytest.fixture(autouse=True)
def _wal_timer_threads_end_with_the_test(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    yield from guard_wal_timer_threads(monkeypatch)


@pytest.fixture(autouse=True)
def _quiet_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "999999")
    monkeypatch.setenv("HFT_WAL_DISK_MIN_MB", "1")


def _count_directory_syncs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    real_fsync = os.fsync
    synced: list[int] = []

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return synced


async def _publish_one_synced_and_one_coalesced_file(writer: WALBatchWriter) -> None:
    writer._dir_fsync_min_ms = WINDOW_MS
    assert await writer.add("orders", [{"id": 1}])
    assert await writer.flush()
    assert await writer.add("orders", [{"id": 2}])
    assert await writer.flush()


@pytest.mark.asyncio
async def test_coalesced_batch_directory_sync_stays_owed_inside_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = _count_directory_syncs(monkeypatch)
    writer = WALBatchWriter(str(tmp_path))
    try:
        await _publish_one_synced_and_one_coalesced_file(writer)
        assert len(synced) == 1
        assert writer._pending_dir_fsync
        assert await writer.flush()
        assert len(synced) == 1
        assert writer._pending_dir_fsync
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_coalesced_batch_directory_sync_is_forced_by_the_final_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = _count_directory_syncs(monkeypatch)
    writer = WALBatchWriter(str(tmp_path))
    await _publish_one_synced_and_one_coalesced_file(writer)
    assert len(synced) == 1
    writer.stop()
    assert len(synced) == 2
    assert not writer._pending_dir_fsync


@pytest.mark.asyncio
async def test_coalesced_batch_directory_sync_completes_on_flush_after_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = _count_directory_syncs(monkeypatch)
    writer = WALBatchWriter(str(tmp_path))
    try:
        await _publish_one_synced_and_one_coalesced_file(writer)
        with writer._fsync_state_lock:
            writer._last_dir_fsync_ts -= WINDOW_PASSED_S
        assert await writer.flush()
        assert len(synced) == 2
        assert not writer._pending_dir_fsync
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_background_timer_completes_a_coalesced_directory_sync_after_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "10")
    real_fsync = os.fsync
    synced: list[int] = []
    second_sync = threading.Event()

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(fd)
            if len(synced) == 2:
                second_sync.set()
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    writer = WALBatchWriter(str(tmp_path))
    try:
        await _publish_one_synced_and_one_coalesced_file(writer)
        assert len(synced) == 1
        with writer._fsync_state_lock:
            writer._last_dir_fsync_ts -= WINDOW_PASSED_S
        assert second_sync.wait(timeout=5.0)
        with writer._fsync_state_lock:
            assert not writer._pending_dir_fsync
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_direct_writer_coalesced_directory_sync_is_completed_at_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HFT_WAL_BATCH_ENABLED", "0")
    synced = _count_directory_syncs(monkeypatch)
    writer = DataWriter(wal_dir=str(tmp_path))
    writer.wal._dir_fsync_min_ms = WINDOW_MS
    assert await writer.wal.write("orders", [{"id": 1}])
    assert await writer.wal.write("orders", [{"id": 2}])
    assert len(synced) == 1
    await writer.shutdown()
    assert len(synced) == 2


@pytest.mark.asyncio
async def test_direct_writer_has_no_owed_directory_sync_when_every_write_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced = _count_directory_syncs(monkeypatch)
    writer = WALWriter(str(tmp_path))
    assert await writer.write("orders", [{"id": 1}])
    assert len(synced) == 1
    assert writer.sync_pending_directory()
    assert len(synced) == 1


@pytest.mark.asyncio
async def test_failed_batch_directory_sync_stays_owed_and_the_next_flush_retries_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fsync = os.fsync
    synced: list[int] = []
    failures = [True]

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            if len(synced) >= 1 and failures:
                failures.pop()
                raise OSError("injected directory sync failure")
            synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    writer = WALBatchWriter(str(tmp_path))
    try:
        writer._dir_fsync_min_ms = WINDOW_MS
        assert await writer.add("orders", [{"id": 1}])
        assert await writer.flush()
        with writer._fsync_state_lock:
            writer._last_dir_fsync_ts -= WINDOW_PASSED_S
        assert await writer.add("orders", [{"id": 2}])
        assert not await writer.flush()
        assert writer._pending_dir_fsync
        assert await writer.flush()
        assert len(synced) == 2
        assert not writer._pending_dir_fsync
    finally:
        writer.stop()


def test_directory_sync_is_owed_only_once_the_window_allows_it(tmp_path: Path) -> None:
    writer = WALBatchWriter(str(tmp_path))
    try:
        writer._dir_fsync_min_ms = WINDOW_MS
        writer._last_dir_fsync_ts = time.monotonic()
        assert not writer._directory_sync_is_owed()
        writer._pending_dir_fsync = True
        assert not writer._directory_sync_is_owed()
        writer._last_dir_fsync_ts -= WINDOW_PASSED_S
        assert writer._directory_sync_is_owed()
        writer._pending_dir_fsync = False
        assert not writer._directory_sync_is_owed()
    finally:
        writer.stop()


@pytest.mark.asyncio
async def test_shutdown_sync_runs_off_loop_after_inflight_inserts(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("HFT_WAL_BATCH_ENABLED", "0")
    writer = DataWriter(wal_dir=str(tmp_path))
    calls = []

    def capture():
        calls.append((threading.get_ident(), writer._insert_semaphore.locked()))
        return True

    monkeypatch.setattr(type(writer.wal), "sync_pending_directory", lambda _: capture())
    for _ in range(writer._max_concurrent_inserts):
        await writer._insert_semaphore.acquire()
        asyncio.get_running_loop().call_soon(writer._insert_semaphore.release)
    await writer.shutdown()
    assert len(calls) == 1
    assert calls[0][0] != threading.get_ident()
    assert not calls[0][1]
