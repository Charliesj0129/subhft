"""In-window ledger journal: a mlocked MAP_SHARED ring on tmpfs plus an ext4 drainer.

Record layout (docs/modules/pending-exposure-ledger.md, "Hot-path journal"):
eight little-endian int64 words, one cache line per record.

    w0 seq       strictly increasing from 1 per journal epoch, 0 = empty slot
    w1 op        OP_* below
    w2 order_id  kernel-issued, 0 for non-order ops
    w3 packed    strategy_idx << 32 | symbol_idx << 16 | side (CHECKPOINT: checksum)
    w4 qty       signed; ACK and TERMINAL carry the cumulative fill, NO_CUMULATIVE = -1
    w5 price     scaled x10000
    w6 ts_ns     timebase / kernel clock
    w7 commit    seq ^ COMMIT_XOR, written last with a release store

Append protocol (journal_append, compiled, nogil, single producer): check the
sticky full flag, claim slot (seq - 1) & mask, store w7 = 0, release fence,
store w0..w6, release-store w7 = seq ^ COMMIT_XOR, then advance the producer
cursor. A slot is reused only after the drainer has made the record it held
durable on disk (J_RELEASED), so a published record never disappears from both
the ring and the disk at once. When the ring has no free slot the append sets
J_FULL and refuses; J_FULL stays set (every append is refused, R_JOURNAL_FULL)
until the drainer has emptied the ring to half capacity, and is never cleared
by the producer. Nothing is dropped: a refused record was never claimed.

The state sequence (journal_state_seq, the ledger mirror's numbering) is every
committed record except CHECKPOINT and EPOCH_START; the producer counts only
those two in J_NON_STATE, so a common append pays no extra store. journal_append_state adds a
CHECKPOINT (w3 = hotpath.ledger.ledger_checksum of the kernel arena, w4 = the
state sequence) after every J_CKPT_EVERY transitions; the mirror recomputes the
checksum with risk/ledger_checksum.py and HALTs on a difference.

A kernel that does not append itself learns the full state through a word it
already reads: attach_full_flag(ctl, K_JOURNAL_FULL) makes the journal store 1
there on every refusal and whenever the drainer sees J_FULL or fails, and 0
only when the drainer clears J_FULL; kernel.emit_intents rejects NEW with
R_JOURNAL_FULL while it is set.

Exactly one thread may produce at a time. HotpathJournal.append serialises
Python callers with a lock; the compiled kernel calls journal_append directly
and then no Python caller may append.

The drainer thread is off the critical path. It copies committed records in
sequence order to segment files, calls fdatasync once per batch (group commit),
then stores J_RELEASED. Segments rotate every segment_records records; a new
segment's header and directory entry are synced before records go into it.

Recovery (recover): a process crash leaves the tmpfs ring intact, so the ring
supplies the records past the last fsynced one; an OS crash loses tmpfs and
the disk segments supply the prefix up to the last fsynced record, and the
missing suffix is reported as a gap for broker reconciliation to close. The
reader accepts an incomplete or uncommitted record only as the final record of
the last segment (or the ring slot of the next sequence); an invalid record
followed by a valid one, a sequence gap inside the ring or inside the segments,
a record in the wrong ring slot, or a ring record that disagrees with the disk
copy raises JournalCorruptError.

The commit word guards the sequence only; the spec has no payload checksum, so
a payload corrupted after a successful commit is not detected here.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import mmap
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import structlog
from numba import njit

from hft_platform.core.write_all import write_all
from hft_platform.hotpath._intrinsics import fence_release, load_acquire, rdtsc, store_release
from hft_platform.hotpath.ledger import ledger_checksum
from hft_platform.hotpath.risk import R_JOURNAL_FULL as R_JOURNAL_FULL
from hft_platform.ipc import SHM_ROOT
from hft_platform.observability.metrics import get_metrics
from hft_platform.risk.ledger_journal import JournalCorruptError, JournalError

logger = structlog.get_logger(__name__)

REC_WORDS: Final = 8
REC_BYTES: Final = 64
COMMIT_XOR: Final = 0x5A5A5A5A5A5A5A5A
NO_CUMULATIVE: Final = -1

OP_ADMIT: Final = 1
OP_MARK_SENT: Final = 2
OP_REJECT_UNSENT: Final = 3
OP_ACK: Final = 4
OP_TERMINAL: Final = 5
OP_OBSERVE_DEAL: Final = 6
OP_BEGIN_APPLY: Final = 7
OP_FINISH_APPLY: Final = 8
OP_FAIL_APPLY: Final = 9
OP_ORPHAN: Final = 10
OP_RESOLVE: Final = 11
OP_FREEZE: Final = 12
OP_UNFREEZE: Final = 13
OP_ABORT_UNCALLED: Final = 14
OP_SEED_POSITION: Final = 15
OP_CHECKPOINT: Final = 16
OP_EPOCH_START: Final = 17

SIDE_BUY: Final = 0
SIDE_SELL: Final = 1

RING_MAGIC: Final = 0x4A524E47_48465431
SEG_MAGIC: Final = 0x4A534547_48465431
VERSION: Final = 1
HEADER_WORDS: Final = 512
H_MAGIC: Final = 0
H_VERSION: Final = 1
H_CAPACITY: Final = 2
H_EPOCH: Final = 3
J_NEXT: Final = 16
J_NON_STATE: Final = 17
J_CKPT_EVERY: Final = 18
J_RELEASED: Final = 32
J_FULL: Final = 48
J_REFUSED: Final = 56

DEFAULT_SHM_DIR: Final = os.fspath(SHM_ROOT)
SEGMENT_SUBDIR: Final = "hotpath_journal"
DEFAULT_CHECKPOINT_EVERY: Final = 256

MLOCK_REFUSE: Final = "refuse"
MLOCK_WARN: Final = "warn"
METRIC_COMPONENT: Final = "hotpath_journal"
METRIC_REASON: Final = "R_JOURNAL_FULL"
METRIC_STRATEGY: Final = "hotpath"

_SYNC_STATS: Final = 1 << 16


class JournalFullError(JournalError):
    """The ring is full; the record was refused, not dropped."""


class JournalMlockError(JournalError):
    """mlock failed and the policy is to refuse."""


class JournalRingSpaceError(JournalError):
    """The ring directory (a tmpfs such as /dev/shm) is missing or has too little free space."""


class JournalReplayError(JournalError):
    """A recovered record cannot be expressed as a PendingExposureLedger operation."""


@njit(cache=True, nogil=True)
def pack_scope(strategy_idx: int, symbol_idx: int, side: int) -> int:
    return ((strategy_idx & 0xFFFF) << 32) | ((symbol_idx & 0xFFFF) << 16) | (side & 1)


def unpack_scope(packed: int) -> tuple[int, int, int]:
    return (packed >> 32) & 0xFFFF, (packed >> 16) & 0xFFFF, packed & 1


@njit(cache=True, nogil=True)
def journal_full(ctl) -> int:
    return load_acquire(ctl, J_FULL)


@njit(cache=True, nogil=True)
def journal_append(ctl, recs, mask, op, order_id, packed, qty, price, ts_ns) -> int:
    """Append one record; return its sequence, or 0 when refused (R_JOURNAL_FULL)."""
    if load_acquire(ctl, J_FULL) != 0:
        ctl[J_REFUSED] += 1
        return 0
    seq = ctl[J_NEXT]
    if seq - load_acquire(ctl, J_RELEASED) > mask + 1:
        store_release(ctl, J_FULL, 1)
        ctl[J_REFUSED] += 1
        return 0
    base = ((seq - 1) & mask) * 8
    recs[base + 7] = 0
    fence_release()
    recs[base] = seq
    recs[base + 1] = op
    recs[base + 2] = order_id
    recs[base + 3] = packed
    recs[base + 4] = qty
    recs[base + 5] = price
    recs[base + 6] = ts_ns
    store_release(recs, base + 7, seq ^ COMMIT_XOR)
    ctl[J_NEXT] = seq + 1
    if op == OP_CHECKPOINT or op == OP_EPOCH_START:
        ctl[J_NON_STATE] += 1
    return seq


@njit(cache=True, nogil=True)
def journal_state_seq(ctl) -> int:
    """Committed records except CHECKPOINT and EPOCH_START: the ledger mirror's state sequence."""
    return ctl[J_NEXT] - 1 - ctl[J_NON_STATE]


@njit(cache=True, nogil=True)
def journal_checkpoint(ctl, recs, mask, lg, ts_ns) -> int:
    """Append CHECKPOINT now: w3 = ledger_checksum(lg), w4 = the journal state sequence.

    Returns the CHECKPOINT sequence, or 0 when refused (R_JOURNAL_FULL).
    """
    return journal_append(ctl, recs, mask, OP_CHECKPOINT, 0, ledger_checksum(lg), journal_state_seq(ctl), 0, ts_ns)


@njit(cache=True, nogil=True)
def journal_append_state(ctl, recs, mask, lg, op, order_id, packed, qty, price, ts_ns) -> int:
    """Append one ledger transition, then a CHECKPOINT every ctl[J_CKPT_EVERY] transitions.

    lg is the kernel ledger arena after the transition was applied. The state
    sequence counts every committed record except CHECKPOINT and EPOCH_START,
    the numbering the ledger mirror uses. A refused CHECKPOINT is skipped; the
    next one is due after another J_CKPT_EVERY transitions. Returns the
    transition's sequence, or 0 when it was refused (R_JOURNAL_FULL).
    """
    seq = journal_append(ctl, recs, mask, op, order_id, packed, qty, price, ts_ns)
    if seq != 0 and op != OP_CHECKPOINT and op != OP_EPOCH_START:
        every = ctl[J_CKPT_EVERY]
        if every > 0 and journal_state_seq(ctl) % every == 0:
            journal_checkpoint(ctl, recs, mask, lg, ts_ns)
    return seq


@njit(cache=True, nogil=True)
def journal_append_rows(ctl, recs, mask, rows, start, witness) -> int:
    """Append rows[start:] (columns op, order_id, packed, qty, price, ts_ns) until refused.

    After each committed record its sequence is release-stored into witness[0].
    Returns the index of the first row not appended. Used by the crash probe
    and the tests to keep the process inside the append path.
    """
    i = start
    n = rows.shape[0]
    while i < n:
        seq = journal_append(ctl, recs, mask, rows[i, 0], rows[i, 1], rows[i, 2], rows[i, 3], rows[i, 4], rows[i, 5])
        if seq == 0:
            return i
        store_release(witness, 0, seq)
        i += 1
    return i


@njit(cache=True, nogil=True)
def journal_bench(ctl, recs, mask, n, ticks) -> int:
    """Append n records, storing the TSC ticks of each append in ticks; return appended count."""
    done = 0
    for i in range(n):
        t0 = rdtsc()
        seq = journal_append(ctl, recs, mask, OP_ADMIT, i + 1, 0, 1, 10000, i)
        t1 = rdtsc()
        ticks[i] = t1 - t0
        if seq == 0:
            break
        done += 1
    return done


def _libc_mlock(addr: int, length: int) -> int:
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    if libc.mlock(ctypes.c_void_p(addr), ctypes.c_size_t(length)) != 0:
        return ctypes.get_errno()
    return 0


_mlock: Callable[[int, int], int] = _libc_mlock
_fdatasync: Callable[[int], None] = os.fdatasync


def default_mlock_policy() -> str:
    """HFT_JOURNAL_MLOCK if set, else refuse when HFT_ORDER_MODE is live, else warn."""
    explicit = os.environ.get("HFT_JOURNAL_MLOCK")
    if explicit:
        return explicit
    return MLOCK_REFUSE if os.environ.get("HFT_ORDER_MODE", "").strip().lower() == "live" else MLOCK_WARN


def _segment_name(epoch: int, first_seq: int) -> str:
    return f"journal-e{epoch:06d}-s{first_seq:020d}.seg"


def _segment_header(epoch: int, first_seq: int) -> bytes:
    words = np.zeros(REC_WORDS, dtype="<i8")
    words[0] = SEG_MAGIC
    words[1] = VERSION
    words[2] = epoch
    words[3] = first_seq
    words[7] = SEG_MAGIC ^ epoch ^ first_seq ^ COMMIT_XOR
    return words.tobytes()


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_ring_space(ring_path: str | os.PathLike[str], size: int) -> None:
    """Refuse a ring whose directory is missing or cannot hold size bytes.

    tmpfs accepts ftruncate beyond its free space (the file is sparse), so
    without this check a too-small /dev/shm shows up later as a failed mlock or
    a SIGBUS on the first append that touches an unbacked page.
    """
    directory = os.path.dirname(os.path.abspath(os.fspath(ring_path)))
    if not os.path.isdir(directory):
        raise JournalRingSpaceError(
            f"journal ring directory {directory} is missing; mount a tmpfs there (for example /dev/shm)"
        )
    stats = os.statvfs(directory)
    free = stats.f_bavail * stats.f_frsize
    if free < size:
        raise JournalRingSpaceError(
            f"journal ring directory {directory} has {free} bytes free and the ring needs {size}; "
            "raise the container shm_size or lower the journal capacity"
        )


def shm_paths(
    name: str, wal_dir: str | os.PathLike[str], *, epoch: int, shm_dir: str | os.PathLike[str] = DEFAULT_SHM_DIR
) -> tuple[str, str]:
    """Ring path on tmpfs and segment directory under the WAL directory for one journal epoch.

    The ring file is per epoch (an existing ring is the previous epoch's
    recovery input); the segment directory is shared by every epoch of name,
    and segment file names carry the epoch.
    """
    if not name or os.sep in name or name.startswith("."):
        raise ValueError(f"journal name must be a plain file name component, got {name!r}")
    if epoch < 1:
        raise ValueError("epoch must be positive")
    ring_path = os.path.join(os.fspath(shm_dir), f"hft-hotpath-journal-{name}-e{epoch:06d}.ring")
    segment_dir = os.path.join(os.fspath(wal_dir), SEGMENT_SUBDIR, name)
    return ring_path, segment_dir


class HotpathJournal:
    """Owner of one journal epoch: the mlocked tmpfs ring and the drainer thread.

    Construction creates the ring file (it must not exist: an existing ring
    belongs to a crashed epoch and is input to recover), sizes it, maps it
    MAP_SHARED, mlocks it and writes the header. start() appends EPOCH_START
    and starts the drainer. close() stops the drainer after a final drain and
    unmaps; it blocks and is shutdown-only. capacity must be a power of two.

    mlock_policy "refuse" raises JournalMlockError when mlock fails; "warn"
    logs hotpath_journal_mlock_failed and continues. The risk under "warn" is
    that the ring pages can be swapped out, so an append can take a major
    page fault (milliseconds) inside the admission window.
    """

    __slots__ = (
        "ring_path",
        "segment_dir",
        "epoch",
        "capacity",
        "mask",
        "segment_records",
        "batch_max",
        "fsync",
        "idle_wait_s",
        "mlocked",
        "_fd",
        "_map",
        "words",
        "ctl",
        "recs",
        "_rows",
        "_lock",
        "_stop",
        "_thread",
        "_seg_fd",
        "_seg_count",
        "_drained",
        "_sync_ns",
        "_sync_records",
        "_batches",
        "_reported_refused",
        "_was_full",
        "_full_flag",
        "_full_index",
        "drainer_error",
    )

    def __init__(
        self,
        ring_path: str | os.PathLike[str],
        segment_dir: str | os.PathLike[str],
        *,
        epoch: int = 1,
        capacity: int = 4096,
        segment_records: int = 1 << 16,
        batch_max: int = 1024,
        fsync: bool = True,
        idle_wait_s: float = 0.0002,
        mlock_policy: str | None = None,
        checkpoint_every: int = DEFAULT_CHECKPOINT_EVERY,
    ) -> None:
        if capacity <= 0 or capacity & (capacity - 1):
            raise ValueError(f"journal capacity must be a power of two, got {capacity}")
        if epoch < 1 or segment_records < 1 or batch_max < 1:
            raise ValueError("epoch, segment_records and batch_max must be positive")
        if checkpoint_every < 0:
            raise ValueError("checkpoint_every must be zero (off) or positive")
        policy = default_mlock_policy() if mlock_policy is None else mlock_policy
        if policy not in (MLOCK_REFUSE, MLOCK_WARN):
            raise ValueError(f"mlock_policy must be {MLOCK_REFUSE!r} or {MLOCK_WARN!r}, got {policy!r}")
        self.ring_path = os.fspath(ring_path)
        self.segment_dir = os.fspath(segment_dir)
        self.epoch = epoch
        self.capacity = capacity
        self.mask = capacity - 1
        self.segment_records = segment_records
        self.batch_max = batch_max
        self.fsync = fsync
        self.idle_wait_s = idle_wait_s
        size = (HEADER_WORDS + capacity * REC_WORDS) * 8
        check_ring_space(self.ring_path, size)
        os.makedirs(self.segment_dir, exist_ok=True)
        self._fd = os.open(self.ring_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            os.ftruncate(self._fd, size)
            self._map = mmap.mmap(self._fd, size, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE)
        except OSError:
            os.close(self._fd)
            os.unlink(self.ring_path)
            raise
        self.words = np.frombuffer(self._map, dtype=np.int64)
        self.ctl = self.words[:HEADER_WORDS]
        self.recs = self.words[HEADER_WORDS:]
        self._rows = self.recs.reshape(capacity, REC_WORDS)
        errno = _mlock(self.words.ctypes.data, size)
        self.mlocked = errno == 0
        if not self.mlocked:
            if policy == MLOCK_REFUSE:
                self._release_map()
                os.unlink(self.ring_path)
                raise JournalMlockError(f"mlock of the journal ring failed with errno {errno}")
            logger.warning(
                "hotpath_journal_mlock_failed",
                errno=errno,
                path=self.ring_path,
                risk="ring pages may be swapped; an append can take a major page fault in the admission window",
            )
        self.ctl[H_MAGIC] = RING_MAGIC
        self.ctl[H_VERSION] = VERSION
        self.ctl[H_CAPACITY] = capacity
        self.ctl[H_EPOCH] = epoch
        self.ctl[J_NEXT] = 1
        self.ctl[J_RELEASED] = 0
        self.ctl[J_NON_STATE] = 0
        self.ctl[J_CKPT_EVERY] = checkpoint_every
        self._full_flag: np.ndarray | None = None
        self._full_index = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seg_fd = -1
        self._seg_count = 0
        self._drained = 0
        self._sync_ns = np.zeros(_SYNC_STATS, dtype=np.int64)
        self._sync_records = np.zeros(_SYNC_STATS, dtype=np.int64)
        self._batches = 0
        self._reported_refused = 0
        self._was_full = False
        self.drainer_error: BaseException | None = None
        metrics = get_metrics()
        if metrics is not None:
            metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(0)
            metrics.risk_reject_total.labels(reason=METRIC_REASON, strategy=METRIC_STRATEGY).inc(0)

    def _release_map(self) -> None:
        for name in ("_rows", "recs", "ctl", "words"):
            delattr(self, name)
        os.close(self._fd)
        self._fd = -1
        try:
            self._map.close()
        except BufferError:
            logger.warning("hotpath_journal_unmap_deferred", path=self.ring_path)

    @property
    def last_seq(self) -> int:
        return int(self.ctl[J_NEXT]) - 1

    @property
    def released_seq(self) -> int:
        """Highest sequence durable on disk (fdatasync returned when fsync=True)."""
        return int(self.ctl[J_RELEASED])

    @property
    def full(self) -> bool:
        return bool(self.ctl[J_FULL])

    @property
    def refused(self) -> int:
        return int(self.ctl[J_REFUSED])

    @property
    def state_seq(self) -> int:
        """Committed records except CHECKPOINT and EPOCH_START (the mirror's state sequence)."""
        return int(journal_state_seq(self.ctl))

    @classmethod
    def in_shm(
        cls,
        name: str,
        wal_dir: str | os.PathLike[str],
        *,
        epoch: int = 1,
        shm_dir: str | os.PathLike[str] = DEFAULT_SHM_DIR,
        **kwargs: Any,
    ) -> HotpathJournal:
        """Ring on tmpfs (shm_dir, default /dev/shm), group-committed segments under wal_dir; see shm_paths."""
        ring_path, segment_dir = shm_paths(name, wal_dir, epoch=epoch, shm_dir=shm_dir)
        return cls(ring_path, segment_dir, epoch=epoch, **kwargs)

    def attach_full_flag(self, flag: np.ndarray, index: int) -> None:
        """Publish the full state into flag[index] (the kernel's ctl[K_JOURNAL_FULL]).

        Stored 1 by a refused append, by every drainer pass that sees J_FULL and
        when the drainer fails; stored 0 only when the drainer clears J_FULL.
        The current state is published at once.
        """
        if flag.dtype != np.int64 or flag.ndim != 1 or not 0 <= index < flag.shape[0]:
            raise ValueError("full flag must be a 1-d int64 array and index inside it")
        with self._lock:
            self._full_flag = flag
            self._full_index = index
            self._publish_full(1 if self.drainer_error is not None or self.ctl[J_FULL] else 0)

    def _publish_full(self, value: int) -> None:
        flag = self._full_flag
        if flag is not None:
            store_release_py(flag, self._full_index, value)

    def append(self, op: int, order_id: int, packed: int, qty: int, price: int, ts_ns: int) -> int:
        """Python-side append under the producer lock; raises JournalFullError when refused."""
        with self._lock:
            seq = journal_append(self.ctl, self.recs, self.mask, op, order_id, packed, qty, price, ts_ns)
            if seq == 0:
                self._publish_full(1)
        if seq == 0:
            raise JournalFullError(METRIC_REASON)
        return int(seq)

    def append_state(
        self, lg: np.ndarray, op: int, order_id: int, packed: int, qty: int, price: int, ts_ns: int
    ) -> int:
        """append for a ledger transition already applied to lg, plus the CHECKPOINT when one is due."""
        with self._lock:
            seq = journal_append_state(self.ctl, self.recs, self.mask, lg, op, order_id, packed, qty, price, ts_ns)
            if seq == 0:
                self._publish_full(1)
        if seq == 0:
            raise JournalFullError(METRIC_REASON)
        return int(seq)

    def checkpoint(self, lg: np.ndarray, ts_ns: int) -> int:
        """Append a CHECKPOINT of lg now; raises JournalFullError when refused."""
        with self._lock:
            seq = journal_checkpoint(self.ctl, self.recs, self.mask, lg, ts_ns)
            if seq == 0:
                self._publish_full(1)
        if seq == 0:
            raise JournalFullError(METRIC_REASON)
        return int(seq)

    def start(self) -> None:
        """Append EPOCH_START when the ring is still empty, then start the drainer."""
        if self._thread is not None:
            raise JournalError("journal already started")
        if int(self.ctl[J_NEXT]) == 1:
            self.append(OP_EPOCH_START, 0, self.epoch, 0, 0, time.monotonic_ns())
        self._thread = threading.Thread(target=self._run, name="hotpath-journal-drainer", daemon=True)
        self._thread.start()

    def kill_drainer(self) -> None:
        """Stop the drainer without a final drain (crash simulation for tests)."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)

    def close(self, timeout_s: float = 5.0, *, drain: bool = True) -> bool:
        """Stop and join the drainer, final drain unless drain=False, close the segment, unmap.

        The ring file stays on tmpfs: it is the process-crash recovery input and
        the next epoch uses a new path.
        """
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_s)
            if thread.is_alive():
                return False
        if drain and thread is not None and self.drainer_error is None:
            self._drain_once()
        if self._seg_fd >= 0:
            os.close(self._seg_fd)
            self._seg_fd = -1
        if self._fd >= 0:
            self._release_map()
        return True

    def sync_stats(self) -> dict[str, float]:
        """fdatasync batch statistics in microseconds, over the last 65,536 batches."""
        n = min(self._batches, _SYNC_STATS)
        if n == 0:
            return {"batches": 0}
        us = self._sync_ns[:n] / 1000.0
        recs = self._sync_records[:n]
        return {
            "batches": float(self._batches),
            "p50_us": float(np.percentile(us, 50)),
            "p99_us": float(np.percentile(us, 99)),
            "max_us": float(us.max()),
            "mean_us": float(us.mean()),
            "mean_records_per_batch": float(recs.mean()),
        }

    def _open_segment(self, first_seq: int) -> None:
        if self._seg_fd >= 0:
            os.close(self._seg_fd)
            self._seg_fd = -1
        path = os.path.join(self.segment_dir, _segment_name(self.epoch, first_seq))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_CLOEXEC, 0o600)
        try:
            write_all(fd, _segment_header(self.epoch, first_seq), os.write)
            if self.fsync:
                _fdatasync(fd)
                _fsync_dir(self.segment_dir)
        except BaseException:
            os.close(fd)
            raise
        self._seg_fd = fd
        self._seg_count = 0

    def _committed_run(self, start: int) -> int:
        rows = self._rows
        mask = self.mask
        seq = start
        limit = start + self.batch_max
        while seq < limit:
            row = rows[(seq - 1) & mask]
            if int(row[7]) != seq ^ COMMIT_XOR or int(row[0]) != seq:
                break
            seq += 1
        return seq - start

    def _drain_once(self) -> int:
        start = self._drained + 1
        n = self._committed_run(start)
        if n == 0:
            return 0
        rows = self._rows
        written = 0
        started = time.perf_counter_ns()
        while written < n:
            if self._seg_fd < 0 or self._seg_count >= self.segment_records:
                if self._seg_fd >= 0 and self.fsync:
                    _fdatasync(self._seg_fd)
                self._open_segment(start + written)
            take = min(n - written, self.segment_records - self._seg_count)
            first = (start + written - 1) & self.mask
            end = first + take
            if end <= self.capacity:
                payload = rows[first:end].tobytes()
            else:
                payload = rows[first:].tobytes() + rows[: end - self.capacity].tobytes()
            write_all(self._seg_fd, payload, os.write)
            self._seg_count += take
            written += take
        if self.fsync:
            _fdatasync(self._seg_fd)
        elapsed = time.perf_counter_ns() - started
        slot = self._batches % _SYNC_STATS
        self._sync_ns[slot] = elapsed
        self._sync_records[slot] = n
        self._batches += 1
        self._drained = start + n - 1
        store_release_py(self.ctl, J_RELEASED, self._drained)
        return n

    def _update_full(self) -> None:
        """Report every full episode (set 1, then 0 when cleared) and every refusal, then clear J_FULL
        once the ring is drained to half capacity. A full episode that starts and is cleared within
        one drainer pass is still reported as both transitions."""
        refused = int(self.ctl[J_REFUSED])
        full = bool(self.ctl[J_FULL])
        metrics = get_metrics()
        if full:
            self._publish_full(1)
        if (full or refused > self._reported_refused) and not self._was_full:
            self._was_full = True
            logger.error("hotpath_journal_full", path=self.ring_path, drained=self._drained, refused=refused)
            if metrics is not None:
                metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(1)
        if refused > self._reported_refused:
            if metrics is not None:
                metrics.risk_reject_total.labels(reason=METRIC_REASON, strategy=METRIC_STRATEGY).inc(
                    refused - self._reported_refused
                )
            self._reported_refused = refused
        can_clear = full and int(self.ctl[J_NEXT]) - 1 - self._drained <= self.capacity // 2
        if self._was_full and (not full or can_clear):
            # Finish reporting before publishing availability. Metrics and
            # logging can block and must stay outside the producer lock.
            logger.info("hotpath_journal_full_cleared", path=self.ring_path, drained=self._drained)
            if metrics is not None:
                metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(0)
            self._was_full = False
        if can_clear:
            with self._lock:
                self._publish_full(0)
                store_release_py(self.ctl, J_FULL, 0)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                drained = self._drain_once()
                self._update_full()
                if drained == 0:
                    self._stop.wait(self.idle_wait_s)
        except Exception as exc:
            with self._lock:
                self.ctl[J_FULL] = 1
                self._publish_full(1)
            try:
                logger.error("hotpath_journal_drainer_failed", error=type(exc).__name__, drained=self._drained)
                metrics = get_metrics()
                if metrics is not None:
                    metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(1)
            finally:
                self.drainer_error = exc


def store_release_py(arr: np.ndarray, index: int, value: int) -> None:
    """Python-side cursor publish. A numpy int64 store is one aligned 8-byte store,
    issued after every store before it on x86 TSO, so it acts as a release store."""
    arr[index] = value


@dataclass(frozen=True, slots=True)
class RingScan:
    records: np.ndarray
    epoch: int
    capacity: int
    released: int
    torn_slot: bool


@dataclass(frozen=True, slots=True)
class SegmentScan:
    records: np.ndarray
    torn_tail: bool
    segments: int


@dataclass(frozen=True, slots=True)
class JournalRecovery:
    """Contiguous records 1..last_seq plus what was lost.

    gap is the number of sequences after last_seq known to exist but not
    recovered contiguously: the ring records stranded behind a hole between the
    disk prefix and the ring run, or up to expected_last_seq (the writer's
    high-water mark from another source). None means unknown: the ring is gone
    and no expected sequence was given.
    """

    records: np.ndarray
    last_seq: int
    disk_last_seq: int
    ring_first_seq: int
    ring_last_seq: int
    source: str
    torn_tail: bool
    gap: int | None


def _valid(row: np.ndarray) -> bool:
    seq = int(row[0])
    return seq > 0 and int(row[7]) == seq ^ COMMIT_XOR


def read_ring(ring_path: str | os.PathLike[str]) -> RingScan:
    """Read the committed run of a ring file left by a crashed process."""
    with open(ring_path, "rb") as handle:
        data = handle.read()
    words = np.frombuffer(data, dtype="<i8")
    if words.size < HEADER_WORDS or int(words[H_MAGIC]) != RING_MAGIC or int(words[H_VERSION]) != VERSION:
        raise JournalCorruptError("ring header invalid")
    capacity = int(words[H_CAPACITY])
    if capacity <= 0 or capacity & (capacity - 1) or words.size != HEADER_WORDS + capacity * REC_WORDS:
        raise JournalCorruptError("ring capacity invalid")
    rows = words[HEADER_WORDS:].reshape(capacity, REC_WORDS)
    mask = capacity - 1
    seqs = rows[:, 0]
    valid = (seqs > 0) & (rows[:, 7] == (seqs ^ COMMIT_XOR))
    released = int(words[J_RELEASED])
    empty = np.zeros(0, dtype=np.int64).reshape(0, REC_WORDS)
    if not valid.any():
        invalid_nonzero = np.flatnonzero(~valid & rows.any(axis=1))
        if invalid_nonzero.size > 1 or (invalid_nonzero.size == 1 and int(invalid_nonzero[0]) != 0):
            raise JournalCorruptError("ring has uncommitted slots and no committed record")
        return RingScan(empty, int(words[H_EPOCH]), capacity, released, bool(invalid_nonzero.size))
    slots = np.flatnonzero(valid)
    if np.any(((seqs[slots] - 1) & mask) != slots):
        raise JournalCorruptError("ring record in the wrong slot")
    top = int(seqs[slots].max())
    seq = top
    while seq > 0 and seq > top - capacity:
        row = rows[(seq - 1) & mask]
        if not _valid(row) or int(row[0]) != seq:
            break
        seq -= 1
    first = seq + 1
    torn = False
    for slot in np.flatnonzero(~valid & rows.any(axis=1)):
        if int(slot) != top & mask:
            raise JournalCorruptError(f"uncommitted ring slot {int(slot)} is not the next sequence")
        torn = True
    if not (first == 1 or first == top - capacity + 1 or (torn and first == top - capacity + 2)):
        raise JournalCorruptError(f"ring gap below sequence {first}")
    order = np.array([(s - 1) & mask for s in range(first, top + 1)], dtype=np.int64)
    return RingScan(rows[order].copy(), int(words[H_EPOCH]), capacity, released, torn)


def read_segments(segment_dir: str | os.PathLike[str], epoch: int) -> SegmentScan:
    """Read every segment of one epoch in sequence order; see the module docstring for the torn-tail rule."""
    prefix = f"journal-e{epoch:06d}-s"
    try:
        names = sorted(name for name in os.listdir(segment_dir) if name.startswith(prefix) and name.endswith(".seg"))
    except FileNotFoundError:
        names = []
    parts: list[np.ndarray] = []
    expected = 1
    torn = False
    for index, name in enumerate(names):
        last = index == len(names) - 1
        with open(os.path.join(segment_dir, name), "rb") as handle:
            data = handle.read()
        if len(data) < REC_BYTES:
            if last:
                torn = True
                break
            raise JournalCorruptError(f"segment {name} has no header")
        header = np.frombuffer(data[:REC_BYTES], dtype="<i8")
        first_seq = int(header[3])
        if (
            int(header[0]) != SEG_MAGIC
            or int(header[1]) != VERSION
            or int(header[2]) != epoch
            or int(header[7]) != SEG_MAGIC ^ epoch ^ first_seq ^ COMMIT_XOR
        ):
            raise JournalCorruptError(f"segment {name} header invalid")
        if first_seq != expected:
            raise JournalCorruptError(f"segment {name} starts at {first_seq}, expected {expected}")
        body = data[REC_BYTES:]
        whole = len(body) // REC_BYTES
        if len(body) % REC_BYTES:
            if not last:
                raise JournalCorruptError(f"segment {name} has a partial record before the last segment")
            torn = True
        rows: np.ndarray = np.frombuffer(body[: whole * REC_BYTES], dtype="<i8").reshape(whole, REC_WORDS)
        seqs = rows[:, 0]
        ok = (seqs == np.arange(expected, expected + whole)) & (rows[:, 7] == (seqs ^ COMMIT_XOR))
        bad = np.flatnonzero(~ok)
        if bad.size:
            cut = int(bad[0])
            if not last or cut != whole - 1:
                raise JournalCorruptError(f"segment {name} record {cut} invalid before the end")
            torn = True
            rows = rows[:cut]
        parts.append(rows)
        expected += rows.shape[0]
    records = np.concatenate(parts) if parts else np.zeros((0, REC_WORDS), dtype=np.int64)
    return SegmentScan(records.astype(np.int64, copy=True), torn, len(names))


def recover(
    ring_path: str | os.PathLike[str] | None,
    segment_dir: str | os.PathLike[str],
    *,
    epoch: int | None = None,
    expected_last_seq: int | None = None,
) -> JournalRecovery:
    """Recover one epoch: tmpfs ring first (process crash), else disk segments (OS crash)."""
    ring: RingScan | None = None
    if ring_path is not None and os.path.exists(ring_path):
        ring = read_ring(ring_path)
        if epoch is not None and ring.epoch != epoch:
            raise JournalCorruptError(f"ring epoch {ring.epoch} differs from {epoch}")
        epoch = ring.epoch
    if epoch is None:
        raise JournalError("epoch is required when the ring is absent")
    disk = read_segments(segment_dir, epoch)
    disk_last = int(disk.records.shape[0])
    records = disk.records
    torn = disk.torn_tail
    ring_first = ring_last = 0
    source = "disk"
    gap: int | None = None if ring is None else 0
    if ring is not None and ring.records.shape[0]:
        ring_first = int(ring.records[0, 0])
        ring_last = int(ring.records[-1, 0])
        overlap_lo = max(ring_first, 1)
        overlap_hi = min(ring_last, disk_last)
        if overlap_hi >= overlap_lo and not np.array_equal(
            ring.records[overlap_lo - ring_first : overlap_hi - ring_first + 1],
            disk.records[overlap_lo - 1 : overlap_hi],
        ):
            raise JournalCorruptError("ring and disk disagree on a record")
        torn = torn or ring.torn_slot
        if ring_first <= disk_last + 1:
            if ring_last > disk_last:
                records = np.concatenate([disk.records, ring.records[disk_last + 1 - ring_first :]])
            source = "ring+disk"
            gap = 0
        else:
            gap = ring_last - disk_last
    elif ring is not None:
        torn = torn or ring.torn_slot
    last = int(records.shape[0])
    if expected_last_seq is not None:
        gap = max(gap or 0, expected_last_seq - last)
    return JournalRecovery(records, last, disk_last, ring_first, ring_last, source, torn, gap)


def fold_state(records: np.ndarray) -> dict[tuple[int, int, int], tuple[int, int, int, int]]:
    """Order state (packed, qty, cumulative, last op) by order_id; used to compare replays."""
    state: dict[tuple[int, int, int], tuple[int, int, int, int]] = {}
    ids: dict[int, tuple[int, int, int]] = {}
    for row in records:
        op = int(row[1])
        oid = int(row[2])
        if op == OP_ADMIT:
            key = (oid, int(row[3]), int(row[5]))
            ids[oid] = key
            state[key] = (int(row[3]), int(row[4]), 0, op)
        elif oid in ids:
            key = ids[oid]
            packed, qty, cum, _ = state[key]
            if op in (OP_ACK, OP_TERMINAL) and int(row[4]) != NO_CUMULATIVE:
                cum = int(row[4])
            state[key] = (packed, qty, cum, op)
    return state


_SIDES: Final = ("BUY", "SELL")


def ledger_records(
    records: np.ndarray, *, account: str, strategies: Sequence[str], symbols: Sequence[str]
) -> list[dict[str, Any]]:
    """Translate journal records into PendingExposureLedger records, in order.

    Mapped ops: SEED_POSITION (set_strategy_position then set_position), ADMIT,
    MARK_SENT, REJECT_UNSENT, ACK and TERMINAL (w4 = cumulative or NO_CUMULATIVE).
    EPOCH_START and CHECKPOINT carry no ledger state and are skipped. Every other
    op needs a broker deal id or freeze scope the 64-byte record does not carry
    and raises JournalReplayError. ADMIT is replayed with unlimited limits and
    reduce_only False: the admission decision was made by the kernel before the
    record was committed and replay must not re-decide it. A no-op transition
    (the ledger returns None) yields no record. One account only: the account is
    derived at admission and multi-account journals are refused upstream.
    """
    from hft_platform.risk.pending_exposure import MAX_QTY, ExposureError, PendingExposureLedger

    ledger = PendingExposureLedger()
    keys: dict[int, tuple[str, str, str, str, int]] = {}
    out: list[dict[str, Any]] = []

    def scope(packed: int) -> tuple[str, str, str]:
        strategy_idx, symbol_idx, side = unpack_scope(packed)
        if strategy_idx >= len(strategies) or symbol_idx >= len(symbols):
            raise JournalReplayError(f"unknown strategy or symbol index in {packed}")
        return strategies[strategy_idx], symbols[symbol_idx], _SIDES[side]

    for row in records:
        op = int(row[1])
        oid = int(row[2])
        qty = int(row[4])
        try:
            if op in (OP_EPOCH_START, OP_CHECKPOINT):
                continue
            if op == OP_SEED_POSITION:
                strategy, symbol, _ = scope(int(row[3]))
                out.append(ledger.set_strategy_position(strategy, symbol, qty))
                out.append(ledger.set_position(account, strategy, symbol, qty))
                continue
            if op == OP_ADMIT:
                if oid in keys:
                    raise JournalReplayError(f"order id {oid} admitted twice")
                strategy, symbol, side = scope(int(row[3]))
                record = ledger.admit((account, strategy, symbol, side), qty, MAX_QTY, MAX_QTY, False)
                keys[oid] = (account, strategy, symbol, side, record["order_id"])
                out.append(record)
                continue
            key = keys.get(oid)
            if key is None:
                raise JournalReplayError(f"op {op} for unknown order id {oid}")
            cumulative = None if qty == NO_CUMULATIVE else qty
            if op == OP_MARK_SENT:
                emitted = ledger.mark_sent(key)
            elif op == OP_REJECT_UNSENT:
                emitted = ledger.reject_unsent(key)
            elif op == OP_ACK:
                emitted = ledger.ack(key, None, cumulative, None)
            elif op == OP_TERMINAL:
                emitted = ledger.terminal(key, cumulative)
            else:
                raise JournalReplayError(f"op {op} has no ledger mapping")
        except ExposureError as exc:
            raise JournalReplayError(f"journal op {op} rejected by the ledger at seq {int(row[0])}") from exc
        if emitted is not None:
            out.append(emitted)
    return out


def replay_pending_ledger(
    recovery: JournalRecovery, *, account: str, strategies: Sequence[str], symbols: Sequence[str]
) -> Any:
    """Feed the recovered records to PendingExposureLedger.replay; return the ledger."""
    from hft_platform.risk.pending_exposure import PendingExposureLedger

    records: list[dict[str, Any] | None] = list(
        ledger_records(recovery.records, account=account, strategies=strategies, symbols=symbols)
    )
    return PendingExposureLedger.replay(records)
