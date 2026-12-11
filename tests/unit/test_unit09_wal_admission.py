from unittest.mock import MagicMock

import pytest

from hft_platform.recorder.batcher import Batcher
from hft_platform.recorder.wal import WALBatchWriter
from hft_platform.recorder.writer import DataWriter


@pytest.mark.asyncio
@pytest.mark.parametrize("columnar", [False, True])
@pytest.mark.parametrize("health_fails", [False, True])
async def test_wal_failed_threshold_flush_keeps_one_copy_and_reports_health(
    tmp_path, monkeypatch, columnar, health_fails
):
    monkeypatch.setenv("HFT_WAL_BATCH_INTERVAL_MS", "1")
    monkeypatch.setenv("HFT_WAL_BATCH_MAX_ROWS", "1")
    writer = WALBatchWriter(str(tmp_path))
    writer._timer_running = False
    writer._timer_thread.join(timeout=1)
    assert not writer._timer_thread.is_alive()
    writer._failure_max_rows = 1
    actual_write = writer._write_batch_sync

    def fail_write(*args):
        raise OSError("injected write failure")

    monkeypatch.setattr(writer, "_write_batch_sync", fail_write)
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))
    data_writer = DataWriter(wal_dir=str(tmp_path))
    data_writer._wal_batch_writer = writer
    data_writer._health_tracker = MagicMock()
    if health_fails:

        def record_event(event, **_kwargs):
            if event == "wal_failure":
                raise RuntimeError("health tracker unavailable")

        data_writer._health_tracker.record_event.side_effect = record_event
    batcher = Batcher("orders", writer=data_writer)
    batcher._columnar_enabled = columnar
    await batcher.add({"id": 42})
    await batcher.force_flush()

    assert writer._buffer_rows == 1
    assert writer._admission_stopped
    assert not list(tmp_path.glob("*.jsonl"))
    assert any(call.args[0] == "wal_failure" for call in data_writer._health_tracker.record_event.call_args_list)
    assert all(call.args[0] != "data_loss" for call in data_writer._health_tracker.record_event.call_args_list)
    assert not await writer.add("orders", [{"id": 43}])

    await batcher.add({"id": 43})
    await batcher.force_flush()
    emergency_files = list(tmp_path.glob("emergency_*.jsonl"))
    assert len(emergency_files) == 1
    assert '"id":43' in emergency_files[0].read_text()
    assert writer._buffer_rows == 1

    monkeypatch.setattr(writer, "_write_batch_sync", actual_write)
    assert await writer.flush()
    assert len(list(tmp_path.glob("batch_*.jsonl"))) == 1
