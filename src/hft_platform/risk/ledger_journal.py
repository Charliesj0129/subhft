"""Durable, ordered group-commit journal for PendingExposureLedger records.

The owner event loop calls LedgerJournal.append with each record the ledger
returns, in ledger sequence. Appending stores a reference in a preallocated ring
and wakes a writer thread; it never performs IO and never blocks on a lock held
across IO. The writer thread drains every pending record, encodes them with
msgspec, writes them in one os.write batch and, at the "fsync" durability level,
calls fdatasync once per batch (group commit). It then publishes the highest
durable sequence to the loop with call_soon_threadsafe. LedgerJournal.wait_durable
resolves when a sequence is durable; all waiters of one batch share one future.

Durability levels: "fsync" (default) survives an OS crash or power loss once
wait_durable returns; "write" survives a process crash only, because the data
may still sit in the page cache.

Failure is fail-closed and sticky. A full ring, an out-of-sequence append, an
encode error, or any write or fsync error moves the journal to the failed state:
every later append raises JournalFailedError, every pending and future
wait_durable raises it, the writer stops, the circuit_breaker_state gauge with
component="ledger_journal" is set to 1 and ledger_journal_failed is logged.
Nothing is dropped silently; records accepted before the failure but not yet
durable are reported as not durable. After a failure the process must stop
external actions and recover from the file with replay_ledger.

On-disk frame, little endian: a 24-byte header (magic u32, payload_len u32,
seq u64, payload_crc32 u32, header_crc32 u32) followed by the msgspec JSON
payload. The header checksum covers the first 20 header bytes. Reading accepts
an invalid region only when no valid frame header follows it (a torn tail); an
invalid frame followed by a valid one, a sequence gap, or a sequence out of
order is rejected as corruption.

Rotation and checkpoint hand-off are not implemented; the file grows without
bound until the owner rotates it at a checkpoint boundary (see
docs/modules/pending-exposure-ledger.md).
"""

from __future__ import annotations

import asyncio
import os
import struct
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import msgspec
import structlog

from hft_platform.core.write_all import write_all
from hft_platform.observability.metrics import get_metrics
from hft_platform.risk.pending_exposure import PendingExposureLedger

logger = structlog.get_logger(__name__)

MAGIC: Final = 0x3130_4A4C
HEADER: Final = struct.Struct("<IIQII")
HEADER_SIZE: Final = HEADER.size
_HEADER_BODY: Final = struct.Struct("<IIQI")
_CRC: Final = struct.Struct("<I")
_MAGIC_BYTES: Final = _CRC.pack(MAGIC)
DURABILITY_FSYNC: Final = "fsync"
DURABILITY_WRITE: Final = "write"
_DURABILITY_LEVELS: Final = frozenset({DURABILITY_FSYNC, DURABILITY_WRITE})
METRIC_COMPONENT: Final = "ledger_journal"

_write: Callable[[int, Any], int] = os.write
_fdatasync: Callable[[int], None] = os.fdatasync


class JournalError(Exception):
    """Base class for journal errors."""


class JournalFailedError(JournalError):
    """The journal is in the failed state: no record is accepted or confirmed."""


class JournalCorruptError(JournalError):
    """The journal file has a corrupt record before its end, a gap, or bad order."""


@dataclass(frozen=True, slots=True)
class JournalScan:
    """Result of reading a journal file.

    records are decoded in sequence order. valid_end is the byte offset after
    the last valid record; torn_tail says whether bytes after it were discarded
    as an incomplete final write.
    """

    records: tuple[dict[str, Any], ...]
    valid_end: int
    torn_tail: bool
    last_seq: int


def encode_frame(seq: int, payload: bytes) -> bytes:
    """Return one framed record. Exposed for tests and offline tools."""
    body = _HEADER_BODY.pack(MAGIC, len(payload), seq, zlib.crc32(payload))
    return body + _CRC.pack(zlib.crc32(body)) + payload


def _valid_header_at(data: bytes, offset: int) -> tuple[int, int, int] | None:
    if len(data) - offset < HEADER_SIZE:
        return None
    magic, length, seq, payload_crc, header_crc = HEADER.unpack_from(data, offset)
    if magic != MAGIC or zlib.crc32(data[offset : offset + HEADER_SIZE - 4]) != header_crc:
        return None
    return length, seq, payload_crc


def _later_valid_header(data: bytes, offset: int) -> bool:
    position = data.find(_MAGIC_BYTES, offset + 1)
    while position != -1:
        if _valid_header_at(data, position) is not None:
            return True
        position = data.find(_MAGIC_BYTES, position + 1)
    return False


def scan_bytes(data: bytes, *, start_seq: int = 1) -> JournalScan:
    """Decode framed records; see the module docstring for the torn-tail rule."""
    decoder = msgspec.json.Decoder(dict)
    records: list[dict[str, Any]] = []
    offset = 0
    expected = start_seq
    size = len(data)
    torn = False
    while offset < size:
        header = _valid_header_at(data, offset)
        if header is None:
            if _later_valid_header(data, offset):
                raise JournalCorruptError(f"corrupt record header at offset {offset}")
            torn = True
            break
        length, seq, payload_crc = header
        end = offset + HEADER_SIZE + length
        if end > size:
            torn = True
            break
        payload = data[offset + HEADER_SIZE : end]
        if zlib.crc32(payload) != payload_crc:
            if _later_valid_header(data, offset):
                raise JournalCorruptError(f"corrupt record payload at offset {offset}")
            torn = True
            break
        if seq != expected:
            raise JournalCorruptError(f"journal sequence {seq} at offset {offset}, expected {expected}")
        try:
            record = decoder.decode(payload)
        except msgspec.DecodeError as exc:
            raise JournalCorruptError(f"undecodable record at offset {offset}") from exc
        if record.get("seq") != seq:
            raise JournalCorruptError(f"record sequence does not match its frame at offset {offset}")
        records.append(record)
        expected += 1
        offset = end
    return JournalScan(tuple(records), offset, torn, expected - 1)


def read_journal(path: str | os.PathLike[str], *, start_seq: int = 1) -> JournalScan:
    """Read a journal file offline. Never call this on the event loop."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return JournalScan((), 0, False, start_seq - 1)
    return scan_bytes(data, start_seq=start_seq)


def replay_ledger(
    path: str | os.PathLike[str],
    *,
    snapshot: dict[str, Any] | None = None,
    **capacities: int,
) -> PendingExposureLedger:
    """Rebuild a ledger from a journal file, optionally on top of a checkpoint.

    With a checkpoint, records up to and including its sequence are skipped and
    the first retained record must follow it directly (PendingExposureLedger.replay
    enforces the contiguity).
    """
    after = 0
    if snapshot is not None:
        after = int(snapshot["state"]["seq"])
    scan = read_journal(path)
    if scan.last_seq < after:
        raise JournalCorruptError("journal ends before the checkpoint sequence")
    records: list[dict[str, Any] | None] = [record for record in scan.records if record["seq"] > after]
    return PendingExposureLedger.replay(records, snapshot=snapshot, **capacities)


class LedgerJournal:
    """Single-owner append ring plus one group-commit writer thread.

    Create it, then call start on the owner event loop. append and wait_durable
    must be called only on that loop. close joins the writer thread and is a
    shutdown operation, never a hot-path call.
    """

    __slots__ = (
        "_path",
        "_durability",
        "_capacity",
        "_mask",
        "_slots",
        "_tail",
        "_head",
        "_next_seq",
        "_fd",
        "_wake",
        "_stopping",
        "_thread",
        "_loop",
        "_durable_seq",
        "_written_seq",
        "_waiter",
        "_failed",
        "_batches",
        "_on_batch",
        "torn_tail_discarded",
    )

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        durability: str = DURABILITY_FSYNC,
        exclusive: bool = False,
        capacity: int = 4096,
        on_batch: Callable[[int, int], None] | None = None,
    ) -> None:
        """Open or create the file, truncating a torn tail found by a full scan.

        Construction reads the whole file and is a startup operation. capacity is
        rounded up to a power of two; it bounds the records that are appended
        but not yet durable. on_batch(records, io_ns) is called on the writer
        thread after each durable batch with the write+sync duration, for
        measurement only.
        """
        if durability not in _DURABILITY_LEVELS:
            raise ValueError(f"durability must be one of {sorted(_DURABILITY_LEVELS)}")
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        size = 1
        while size < capacity:
            size <<= 1
        self._path = os.fspath(path)
        self._durability = durability
        self._capacity = size
        self._mask = size - 1
        self._slots: list[dict[str, Any] | None] = [None] * size
        self._tail = 0
        self._head = 0
        scan = JournalScan((), 0, False, 0) if exclusive else read_journal(self._path)
        self.torn_tail_discarded = scan.torn_tail
        created = exclusive or not os.path.exists(self._path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC
        self._fd = os.open(self._path, flags | os.O_EXCL if exclusive else flags, 0o600)
        try:
            if scan.torn_tail:
                os.ftruncate(self._fd, scan.valid_end)
                os.fsync(self._fd)
            if created:
                directory = os.open(os.path.dirname(os.path.abspath(self._path)), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except BaseException:
            os.close(self._fd)
            raise
        self._next_seq = scan.last_seq + 1
        self._durable_seq = scan.last_seq
        self._written_seq = scan.last_seq
        self._wake = threading.Event()
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiter: asyncio.Future[int] | None = None
        self._failed: str | None = None
        self._batches = 0
        self._on_batch = on_batch

    @property
    def durability(self) -> str:
        return self._durability

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def durable_seq(self) -> int:
        """Highest sequence the loop has been told is durable."""
        return self._durable_seq

    @property
    def last_seq(self) -> int:
        """Highest sequence appended, durable or not."""
        return self._next_seq - 1

    @property
    def failed(self) -> str | None:
        """None while healthy, else the failure reason."""
        return self._failed

    @property
    def batches(self) -> int:
        """Number of committed batches; each batch is one write and at most one sync."""
        return self._batches

    def start(self) -> None:
        """Bind to the running loop and start the writer thread."""
        if self._thread is not None:
            raise JournalError("journal already started")
        if self._fd < 0:
            raise JournalError("journal closed")
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._run, name="ledger-journal-writer", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self._thread = None
            raise

    def append(self, record: dict[str, Any]) -> int:
        """Queue one ledger record and return its sequence. Never blocks.

        Raises JournalFailedError when the journal has failed or this append
        makes it fail (ring full, sequence out of order, journal stopping).
        """
        if self._failed is not None:
            raise JournalFailedError(self._failed)
        if self._stopping:
            raise JournalFailedError("stopping")
        seq = record.get("seq") if type(record) is dict else None
        if type(seq) is not int or seq != self._next_seq:
            self._fail("out_of_sequence", None)
            raise JournalFailedError("out_of_sequence")
        tail = self._tail
        if tail - self._head >= self._capacity:
            self._fail("ring_full", None)
            raise JournalFailedError("ring_full")
        self._slots[tail & self._mask] = record
        self._tail = tail + 1
        self._next_seq = seq + 1
        if not self._wake.is_set():
            self._wake.set()
        return seq

    async def wait_durable(self, seq: int) -> None:
        """Return once seq is durable; raise JournalFailedError if it never will be."""
        while self._durable_seq < seq:
            if self._failed is not None:
                raise JournalFailedError(self._failed)
            waiter = self._waiter
            if waiter is None:
                loop = self._loop
                if loop is None:
                    raise JournalError("journal not started")
                waiter = loop.create_future()
                self._waiter = waiter
            await asyncio.shield(waiter)

    def close(self, timeout_s: int = 5) -> bool:
        """Drain pending records, stop and join the writer, then close the file.

        Shutdown only: the join blocks the caller. Returns True when the writer
        thread ended within timeout_s seconds; the file stays open otherwise.
        """
        self._stopping = True
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_s)
            if thread.is_alive():
                return False
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1
        return True

    def _publish(self, seq: int) -> None:
        if seq > self._durable_seq:
            self._durable_seq = seq
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.set_result(seq)

    def _publish_failure(self) -> None:
        waiter = self._waiter
        self._waiter = None
        if waiter is not None and not waiter.done():
            waiter.set_exception(JournalFailedError(self._failed or "failed"))

    def _fail(self, reason: str, exc: BaseException | None) -> None:
        if self._failed is not None:
            return
        self._failed = reason
        logger.error(
            "ledger_journal_failed",
            reason=reason,
            error=type(exc).__name__ if exc is not None else None,
            path=self._path,
            durable_seq=self._written_seq,
            appended_seq=self._next_seq - 1,
        )
        metrics = get_metrics()
        if metrics is not None:
            metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(1)
        self._wake.set()
        loop = self._loop
        if loop is None:
            return
        if threading.current_thread() is self._thread:
            try:
                loop.call_soon_threadsafe(self._publish_failure)
            except RuntimeError:
                logger.error("ledger_journal_loop_closed", reason=reason)
        else:
            self._publish_failure()

    def _run(self) -> None:
        try:
            self._drain()
        except Exception as exc:
            self._fail("writer_error", exc)

    def _drain(self) -> None:
        encoder = msgspec.json.Encoder()
        wake = self._wake
        slots = self._slots
        mask = self._mask
        head = self._head
        seq = self._written_seq
        fsync = self._durability == DURABILITY_FSYNC
        while True:
            if not self._stopping:
                wake.wait()
            wake.clear()
            if self._failed is not None:
                return
            tail = self._tail
            if head == tail:
                if self._stopping:
                    return
                continue
            parts: list[bytes] = []
            try:
                for index in range(head, tail):
                    seq += 1
                    parts.append(encode_frame(seq, encoder.encode(slots[index & mask])))
            except (TypeError, ValueError, msgspec.EncodeError) as exc:
                self._fail("encode_error", exc)
                return
            buffer = b"".join(parts)
            stage = "write_error"
            started = time.perf_counter_ns()
            try:
                write_all(self._fd, buffer, _write)
                if fsync:
                    stage = "fsync_error"
                    _fdatasync(self._fd)
            except OSError as exc:
                self._fail(stage, exc)
                return
            io_ns = time.perf_counter_ns() - started
            for index in range(head, tail):
                slots[index & mask] = None
            head = tail
            self._head = tail
            self._written_seq = seq
            self._batches += 1
            on_batch = self._on_batch
            if on_batch is not None:
                on_batch(len(parts), io_ns)
            loop = self._loop
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(self._publish, seq)
                except RuntimeError:
                    self._fail("loop_closed", None)
                    return
