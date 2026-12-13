"""Exercise ownership transfer from the opening thread to the order loop."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from hft_platform.risk.admission_journal import AdmissionJournal, _private_record
from hft_platform.risk.ledger_journal import JournalFailedError, LedgerJournal, read_journal


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["close", "cancel", "cancel_twice", "start_failure"])
async def test_interrupted_start_closes_the_open_file_once(tmp_path, monkeypatch, action):
    journal = AdmissionJournal(tmp_path)
    writer = Mock(spec=LedgerJournal)
    writer.failed = None
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def open_writer(self):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return writer

    monkeypatch.setattr(AdmissionJournal, "_open", open_writer)
    task = asyncio.create_task(journal.start())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if action == "close":
            journal.close()
            expected = JournalFailedError
        elif action == "start_failure":
            writer.start.side_effect = OSError("synthetic startup failure")
            expected = OSError
        else:
            task.cancel()
            await asyncio.sleep(0)
            if action == "cancel_twice":
                task.cancel()
                await asyncio.sleep(0)
            expected = asyncio.CancelledError
    finally:
        release.set()
    with pytest.raises(expected):
        await task
    assert not journal.ready
    writer.close.assert_called_once_with()
    if action != "start_failure":
        writer.start.assert_not_called()


@pytest.mark.asyncio
async def test_confirmation_requires_a_running_writer_throughout(tmp_path, monkeypatch):
    journal = AdmissionJournal(tmp_path)
    record = {"v": 1, "op": "observe_position", "seq": 1, "args": ("synthetic", "s", "X", 0)}
    with pytest.raises(JournalFailedError):
        journal(record)
    with pytest.raises(JournalFailedError):
        await journal.confirm()
    writer = Mock(spec=LedgerJournal)
    writer.failed = None
    writer.last_seq = 1
    writer.append.return_value = 1
    writer.wait_durable = AsyncMock()
    monkeypatch.setattr(AdmissionJournal, "_open", lambda _: writer)
    await journal.start()
    assert journal(record) == 1
    writer.append.assert_called_once_with(dict(record, args=("single", "s", "X", 0)))
    await journal.confirm()
    writer.wait_durable.assert_awaited_once_with(1)
    writer.wait_durable.side_effect = lambda seq: journal.close()
    with pytest.raises(JournalFailedError, match="stopped"):
        await journal.confirm()
    assert not journal.ready


@pytest.mark.asyncio
async def test_private_fault_stream_rejects_unknown_records_without_a_gap(tmp_path):
    journal = AdmissionJournal(tmp_path)
    await journal.start()
    try:
        for op, args in [("unsupported", ()), ("_replay_fault", (("private", "X"), "fault", ()))]:
            with pytest.raises(JournalFailedError):
                journal({"v": 1, "seq": 1, "op": op, "args": args})
        assert journal({"v": 1, "seq": 1, "op": "_replay_global_fault", "args": ("fault", ())}) == 1
        await journal.confirm()
    finally:
        await asyncio.to_thread(journal.close)
    (path,) = tmp_path.glob("*.journal")
    (row,) = read_journal(path).records
    assert row["op"] == "_replay_global_fault" and row["seq"] == 1
    assert b"private" not in path.read_bytes()


def test_private_record_preserves_ledger_id_and_redacts_the_account():
    record = {"v": 1, "seq": 2, "op": "admit", "order_id": 8, "args": (("private", "s", "X", "BUY"), 1, 2, 2, False)}
    assert _private_record(record) == dict(record, args=(("single", "s", "X", "BUY"), 1, 2, 2, False))
    assert record["args"][0][0] == "private"
