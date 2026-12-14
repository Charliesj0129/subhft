"""Tests for the pending-exposure ledger journal (risk/ledger_journal.py)."""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from hft_platform.risk import ledger_journal
from hft_platform.risk.ledger_journal import (
    DURABILITY_FSYNC,
    DURABILITY_WRITE,
    HEADER_SIZE,
    JournalCorruptError,
    JournalFailedError,
    LedgerJournal,
    read_journal,
    replay_ledger,
)
from hft_platform.risk.pending_exposure import PendingExposureLedger

SCOPE = ("a", "s", "X", "BUY")


def _records() -> list[dict[str, Any]]:
    """A lifecycle covering admit, mark_sent, ack, deal, apply and terminal."""
    book = PendingExposureLedger()
    records = [book.set_strategy_position("s", "X", 0), book.set_position("a", "s", "X", 0)]
    admission = book.admit(SCOPE, 5, 10, 10)
    key = (*SCOPE, admission["order_id"])
    records.append(admission)
    for record in (book.mark_sent(key), book.ack(key), book.observe_deal(key, "d", 2)):
        assert record is not None
        records.append(record)
    begin = book.begin_apply(key, "d")
    assert begin is not None
    records.append(begin)
    records.append(book.finish_apply(key, "d", begin["seq"]))
    terminal = book.terminal(key, cumulative=2)
    assert terminal is not None
    records.append(terminal)
    second = book.admit(SCOPE, 3, 10, 10)
    records.append(second)
    sent = book.mark_sent((*SCOPE, second["order_id"]))
    assert sent is not None
    records.append(sent)
    return records


async def _write_all(path: Path, records: list[dict[str, Any]], durability: str = DURABILITY_FSYNC) -> LedgerJournal:
    journal = LedgerJournal(path, durability=durability, capacity=64)
    journal.start()
    last = 0
    for record in records:
        last = journal.append(record)
    await asyncio.wait_for(journal.wait_durable(last), 5)
    assert journal.close()
    return journal


def _frame_ends(data: bytes) -> list[int]:
    ends = []
    offset = 0
    while offset < len(data):
        length = int.from_bytes(data[offset + 4 : offset + 8], "little")
        offset += HEADER_SIZE + length
        ends.append(offset)
    return ends


def _state(book: PendingExposureLedger) -> Any:
    snapshot = book.snapshot()
    assert isinstance(snapshot, dict)
    return snapshot["state"]


@pytest.mark.parametrize("durability", [DURABILITY_FSYNC, DURABILITY_WRITE])
def test_replay_round_trip_equals_ledger_both_durability_levels(tmp_path: Path, durability: str) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    asyncio.run(_write_all(path, records, durability))
    scan = read_journal(path)
    assert scan.last_seq == len(records)
    assert not scan.torn_tail
    assert _state(replay_ledger(path)) == _state(PendingExposureLedger.replay(list(records)))


def test_replay_after_crash_at_every_offset_equals_last_durable_record(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    asyncio.run(_write_all(path, records))
    data = path.read_bytes()
    ends = _frame_ends(data)
    assert len(ends) == len(records)
    expected = [_state(PendingExposureLedger.replay(list(records[:count]))) for count in range(len(records) + 1)]
    cut_path = tmp_path / "cut.journal"
    for offset in range(len(data) + 1):
        cut_path.write_bytes(data[:offset])
        complete = sum(1 for end in ends if end <= offset)
        scan = read_journal(cut_path)
        assert scan.last_seq == complete
        assert scan.torn_tail == (offset not in (0, *ends))
        assert _state(replay_ledger(cut_path)) == expected[complete]


def test_open_truncates_torn_tail_and_continues_sequence(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    asyncio.run(_write_all(path, records[:4]))
    with open(path, "ab") as handle:
        handle.write(b"\x4c\x4a\x30")
    journal = LedgerJournal(path)
    assert journal.torn_tail_discarded
    assert journal.last_seq == 4

    async def resume() -> None:
        journal.start()
        for record in records[4:]:
            journal.append(record)
        await asyncio.wait_for(journal.wait_durable(len(records)), 5)

    asyncio.run(resume())
    assert journal.close()
    assert _state(replay_ledger(path)) == _state(PendingExposureLedger.replay(list(records)))


@pytest.mark.asyncio
async def test_read_rejects_corrupt_middle_record_payload(tmp_path: Path) -> None:
    path = tmp_path / "ledger.journal"
    await _write_all(path, _records())
    data = bytearray(path.read_bytes())
    data[_frame_ends(bytes(data))[2] + HEADER_SIZE + 3] ^= 0xFF
    path.write_bytes(bytes(data))
    with pytest.raises(JournalCorruptError):
        read_journal(path)
    with pytest.raises(JournalCorruptError):
        LedgerJournal(path)


@pytest.mark.asyncio
async def test_read_rejects_corrupt_middle_record_header(tmp_path: Path) -> None:
    path = tmp_path / "ledger.journal"
    await _write_all(path, _records())
    data = bytearray(path.read_bytes())
    data[_frame_ends(bytes(data))[1] + 5] ^= 0x01
    path.write_bytes(bytes(data))
    with pytest.raises(JournalCorruptError):
        read_journal(path)


@pytest.mark.asyncio
async def test_read_accepts_corrupt_final_record_as_torn_tail(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    await _write_all(path, records)
    data = bytearray(path.read_bytes())
    data[-2] ^= 0xFF
    path.write_bytes(bytes(data))
    scan = read_journal(path)
    assert scan.torn_tail
    assert scan.last_seq == len(records) - 1


@pytest.mark.asyncio
async def test_read_accepts_zero_filled_tail_as_torn(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    await _write_all(path, records)
    with open(path, "ab") as handle:
        handle.write(bytes(4096))
    scan = read_journal(path)
    assert scan.torn_tail
    assert scan.last_seq == len(records)


def test_read_rejects_sequence_gap_and_out_of_order(tmp_path: Path) -> None:
    records = _records()
    frames = [
        ledger_journal.encode_frame(record["seq"], ledger_journal.msgspec.json.encode(record)) for record in records
    ]
    path = tmp_path / "gap.journal"
    path.write_bytes(b"".join(frames[:2] + frames[3:]))
    with pytest.raises(JournalCorruptError):
        read_journal(path)
    path.write_bytes(b"".join([frames[1], frames[0], *frames[2:]]))
    with pytest.raises(JournalCorruptError):
        read_journal(path)


@pytest.mark.asyncio
async def test_fsync_error_enters_failed_state_and_refuses_appends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_sync(fd: int) -> None:
        raise OSError(5, "simulated EIO")

    monkeypatch.setattr(ledger_journal, "_fdatasync", broken_sync)
    records = _records()
    journal = LedgerJournal(tmp_path / "ledger.journal")
    journal.start()
    seq = journal.append(records[0])
    with pytest.raises(JournalFailedError):
        await asyncio.wait_for(journal.wait_durable(seq), 5)
    assert journal.failed == "fsync_error"
    assert journal.durable_seq == 0
    with pytest.raises(JournalFailedError):
        journal.append(records[1])
    assert journal.close()


@pytest.mark.asyncio
async def test_write_error_enters_failed_state_at_write_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_write(fd: int, data: Any) -> int:
        raise OSError(28, "simulated ENOSPC")

    monkeypatch.setattr(ledger_journal, "_write", broken_write)
    journal = LedgerJournal(tmp_path / "ledger.journal", durability=DURABILITY_WRITE)
    journal.start()
    seq = journal.append(_records()[0])
    with pytest.raises(JournalFailedError):
        await asyncio.wait_for(journal.wait_durable(seq), 5)
    assert journal.failed == "write_error"
    assert journal.close()


@pytest.mark.asyncio
async def test_ring_full_enters_failed_state_without_dropping(tmp_path: Path) -> None:
    records = _records()
    journal = LedgerJournal(tmp_path / "ledger.journal", capacity=2)
    for record in records[:2]:
        journal.append(record)
    with pytest.raises(JournalFailedError):
        journal.append(records[2])
    assert journal.failed == "ring_full"
    assert journal.last_seq == 2
    with pytest.raises(JournalFailedError):
        journal.append(records[2])
    assert journal.close()


def test_append_out_of_sequence_enters_failed_state(tmp_path: Path) -> None:
    records = _records()
    journal = LedgerJournal(tmp_path / "ledger.journal")
    with pytest.raises(JournalFailedError):
        journal.append(records[1])
    assert journal.failed == "out_of_sequence"
    assert journal.close()


@pytest.mark.asyncio
async def test_failure_sets_circuit_breaker_metric(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []

    class _Gauge:
        def labels(self, component: str) -> _Gauge:
            calls.append((component, -1))
            return self

        def set(self, value: int) -> None:
            calls.append(("set", value))

    class _Metrics:
        circuit_breaker_state = _Gauge()

    monkeypatch.setattr(ledger_journal, "get_metrics", lambda: _Metrics())
    journal = LedgerJournal(tmp_path / "ledger.journal", capacity=1)
    journal.append(_records()[0])
    with pytest.raises(JournalFailedError):
        journal.append(_records()[1])
    assert calls == [("ledger_journal", -1), ("set", 1)]
    assert journal.close()


@pytest.mark.asyncio
async def test_wait_durable_resolves_in_sequence_order(tmp_path: Path) -> None:
    records = _records()
    journal = LedgerJournal(tmp_path / "ledger.journal")
    journal.start()
    observed: list[tuple[int, int]] = []

    async def waiter(seq: int) -> None:
        await journal.wait_durable(seq)
        observed.append((seq, journal.durable_seq))

    tasks = []
    for record in records:
        seq = journal.append(record)
        tasks.append(asyncio.create_task(waiter(seq)))
    await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert [seq for seq, _ in observed] == sorted(seq for seq, _ in observed)
    assert all(durable >= seq for seq, durable in observed)
    assert len(observed) == len(records)
    assert journal.close()


@pytest.mark.asyncio
async def test_wait_durable_cancel_does_not_cancel_other_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    real_sync = ledger_journal._fdatasync

    def held_sync(fd: int) -> None:
        release.wait(5)
        real_sync(fd)

    monkeypatch.setattr(ledger_journal, "_fdatasync", held_sync)
    journal = LedgerJournal(tmp_path / "ledger.journal")
    journal.start()
    records = _records()
    journal.append(records[0])
    journal.append(records[1])
    first = asyncio.create_task(journal.wait_durable(1))
    second = asyncio.create_task(journal.wait_durable(2))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(second, 5)
    assert first.cancelled()
    assert journal.durable_seq == 2
    assert journal.close()


@pytest.mark.asyncio
async def test_writer_thread_stops_cleanly_after_draining(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    journal = LedgerJournal(path, durability=DURABILITY_WRITE)
    journal.start()
    for record in records:
        journal.append(record)
    assert journal.close(timeout_s=5)
    assert read_journal(path).last_seq == len(records)
    assert not any(thread.name == "ledger-journal-writer" and thread.is_alive() for thread in _threads())
    with pytest.raises(JournalFailedError):
        journal.append({"v": 1, "seq": len(records) + 1, "op": "x", "args": []})


def test_close_without_start_closes_file(tmp_path: Path) -> None:
    journal = LedgerJournal(tmp_path / "ledger.journal")
    assert journal.close()
    assert journal.close()


def test_constructor_rejects_invalid_arguments(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        LedgerJournal(tmp_path / "a.journal", durability="none")
    with pytest.raises(ValueError):
        LedgerJournal(tmp_path / "b.journal", capacity=0)
    assert LedgerJournal(tmp_path / "c.journal", capacity=5).capacity == 8
    assert not os.path.exists(tmp_path / "a.journal")


@pytest.mark.asyncio
async def test_group_commit_batches_concurrent_appends(tmp_path: Path) -> None:
    records = _records()
    sizes: list[int] = []
    journal = LedgerJournal(tmp_path / "ledger.journal", on_batch=lambda count, io_ns: sizes.append(count))
    for record in records:
        journal.append(record)
    journal.start()
    await asyncio.wait_for(journal.wait_durable(len(records)), 5)
    assert sizes[0] == len(records)
    assert journal.batches == 1
    assert journal.close()


def test_replay_with_checkpoint_skips_covered_records(tmp_path: Path) -> None:
    records = _records()
    path = tmp_path / "ledger.journal"
    asyncio.run(_write_all(path, records))
    checkpoint = PendingExposureLedger.replay(list(records[:5])).snapshot()
    assert isinstance(checkpoint, dict)
    rebuilt = replay_ledger(path, snapshot=checkpoint)
    assert _state(rebuilt) == _state(PendingExposureLedger.replay(list(records)))


def _threads() -> list[Any]:
    return threading.enumerate()


def test_invalid_frame_identity_and_short_journal(tmp_path):
    frame = ledger_journal.encode_frame(1, b'{"seq":2}')
    with pytest.raises(JournalCorruptError, match="does not match"):
        ledger_journal.scan_bytes(frame)
    assert not ledger_journal._later_valid_header(b"!" + ledger_journal._MAGIC_BYTES, 0)
    path = tmp_path / "short"
    path.touch()
    book = PendingExposureLedger()
    book.set_strategy_position("s", "X", 0)
    with pytest.raises(JournalCorruptError, match="before the checkpoint"):
        replay_ledger(path, snapshot=book.snapshot())


@pytest.mark.asyncio
async def test_journal_lifecycle_and_failure_without_metrics(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger_journal, "get_metrics", lambda: None)
    journal = LedgerJournal(tmp_path / "log")
    with pytest.raises(ledger_journal.JournalError, match="not started"):
        await journal.wait_durable(1)
    journal.start()
    try:
        with pytest.raises(ledger_journal.JournalError, match="already started"):
            journal.start()
        journal._publish(0)
        journal._fail("first", None)
        journal._fail("second", None)
        with pytest.raises(JournalFailedError, match="first"):
            await journal.wait_durable(1)
    finally:
        assert journal.close()
    closed = LedgerJournal(tmp_path / "closed")
    assert closed.close()
    with pytest.raises(ledger_journal.JournalError, match="closed"):
        closed.start()


@pytest.mark.asyncio
async def test_join_timeout_keeps_writer_fd_open(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def block_batch(count, elapsed):
        entered.set()
        release.wait(5)

    journal = LedgerJournal(tmp_path / "timeout", on_batch=block_batch)
    journal.start()
    try:
        journal.append({"seq": 1})
        assert await asyncio.to_thread(entered.wait, 3)
        assert not journal.close(timeout_s=0)
        assert os.fstat(journal._fd).st_size > 0
    finally:
        release.set()
        assert journal.close()


def test_spurious_wakeup_and_shutdown_drain_without_event_loop(tmp_path, monkeypatch):
    path = tmp_path / "log"
    journal = LedgerJournal(path)

    def wake():
        journal.append({"seq": 1})
        journal._stopping = True

    try:
        journal._wake.set()
        # Drive both wakes synchronously so the first one observes an empty buffer.
        events = iter([lambda: None, wake])
        monkeypatch.setattr(journal._wake, "wait", lambda: next(events)())
        journal._drain()
        assert read_journal(path).last_seq == 1
    finally:
        journal.close()
