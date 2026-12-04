"""Backpressure, health recovery and unkeyed amend rollback after transient failures."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.recorder.disk_monitor import DiskPressureLevel
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.wal_first import WALFirstWriter
from hft_platform.recorder.worker import RecorderService


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_add_waits_for_a_slow_write_once_the_cap_is_reached(tmp_path, monkeypatch, columnar):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    writer._failure_max_rows = 2
    assert await writer.add("orders", [{"id": 1}]) is True

    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), loop.create_future()

    def executor(*args):
        started.set()
        return release

    with monkeypatch.context() as patched:
        patched.setattr(loop, "run_in_executor", executor)
        flushing = asyncio.create_task(writer.flush())
        await asyncio.wait_for(started.wait(), 2)

        async def add():
            if columnar:
                return await writer.add_columnar("orders", ["id"], [[2, 3]], 2)
            return await writer.add("orders", [{"id": 2}, {"id": 3}])

        adding = asyncio.create_task(add())
        for _ in range(5):
            await asyncio.sleep(0)
        waited, buffered = not adding.done(), writer._buffer_rows

        release.set_result(None)
        assert await flushing
        assert await adding is True
    assert waited
    assert buffered == 2
    assert writer._buffer_rows == 0
    assert await writer.flush()
    writer.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
async def test_cancelled_add_retains_rows_while_waiting_for_slow_write(tmp_path, monkeypatch, columnar):
    monkeypatch.setattr(WALBatchWriter, "_flush_timer_loop", lambda self: None)
    writer = WALBatchWriter(str(tmp_path))
    writer._failure_max_rows = 2
    assert await writer.add("orders", [{"id": 1}]) is True
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), loop.create_future()

    def executor(*args):
        started.set()
        return release

    with monkeypatch.context() as patched:
        patched.setattr(loop, "run_in_executor", executor)
        flushing = asyncio.create_task(writer.flush())
        await asyncio.wait_for(started.wait(), 2)
        disk = MagicMock()
        disk.get_level.return_value = DiskPressureLevel.OK
        wal_first = WALFirstWriter(writer, disk)
        adding = asyncio.create_task(
            writer.add_columnar("orders", ["id"], [[2, 3]], 2)
            if columnar
            else wal_first.write("orders", [{"id": 2}, {"id": 3}])
        )
        for _ in range(5):
            await asyncio.sleep(0)
        waiting = not adding.done()
        adding.cancel()
        with pytest.raises(asyncio.CancelledError):
            await adding
        retained = writer._buffer_rows
        release.set_result(None)
        assert await flushing
    assert waiting
    assert retained == 2
    assert await writer.flush()
    writer.stop()
    records = [json.loads(line) for path in tmp_path.glob("*.jsonl") for line in path.read_text().splitlines()]
    assert [row["id"] for row in records if "id" in row] == [2, 3]


def _worker() -> RecorderService:
    worker = RecorderService.__new__(RecorderService)
    worker.healthy = True
    worker._direct_wal_failure = False
    worker._wal_retry_unhealthy = False
    worker.last_write_ok = 0
    worker.writer = MagicMock(_wal_batch_writer=MagicMock(_admission_stopped=False))
    return worker


def test_recorder_is_healthy_again_after_the_retried_write_succeeds():
    worker = _worker()
    worker._record_direct_wal_failure()
    assert worker.healthy is False
    worker._record_direct_wal_success(5)
    assert worker.healthy is True
    assert worker.last_write_ok == 5


def test_a_recovered_write_does_not_hide_an_unrelated_failure():
    worker = _worker()
    worker._record_direct_wal_failure()
    worker.healthy = False
    worker._wal_retry_unhealthy = False
    worker._record_direct_wal_success(5)
    assert worker.healthy is False


def test_unkeyed_amend_refused_locally_gives_its_exposure_back():
    store = ExposureStore(global_max_notional=1_000)
    key = ExposureKey("default", "s", "TX")
    reservation_id = object()
    args = dict(price=100, qty=1, order_key="", target_order_key="order-1", reservation_id=reservation_id)
    assert store.check_and_update_typed(key, intent_type=IntentType.AMEND, **args) == (True, "OK")
    assert store.global_notional == 100
    store._rollback_amend(key, "order-1", reservation_id)
    assert store.global_notional == 0

    store._rollback_amend(key, "order-1", reservation_id)
    assert store.global_notional == 0
