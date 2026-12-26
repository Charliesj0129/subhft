"""Single-producer single-consumer ring of packed int64 records.

The producer and the consumer each own one cursor, kept on separate cache
lines. A slot is written first and published second by a release store of
the producer cursor; the consumer reads the cursor with an acquire load, so
it never sees a published slot half written.

Python-side producers hold producer_lock and Python-side consumers hold
consumer_lock, so several threads (one per broker connection) can share one
ring; the compiled kernel is the only producer or consumer on its own side.
"""

from __future__ import annotations

import platform
import threading

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import BORROW, load_acquire, rdtsc, store_release
from hft_platform.hotpath.layout import EV_INGEST_TSC, EV_SEQ

HEAD = 0
TAIL = 16
CURSOR_WORDS = 32
TAIL_SEEN = HEAD + 1
HEAD_SEEN = TAIL + 1
CACHE_LINE = 64

_X86 = {"x86_64", "amd64"}


class RingFullError(RuntimeError):
    pass


class UnsupportedPlatformError(RuntimeError):
    pass


def aligned_zeros(shape: tuple[int, ...]) -> np.ndarray:
    """An int64 zero array that starts on a cache line, so a 256-byte slot covers four lines and not five."""
    n = int(np.prod(shape))
    raw = np.zeros(n + CACHE_LINE // 8, dtype=np.int64)
    skip = (-raw.ctypes.data % CACHE_LINE) // 8
    return raw[skip : skip + n].reshape(shape)


def require_x86() -> None:
    machine = platform.machine().lower()
    if machine not in _X86:
        raise UnsupportedPlatformError(f"hotpath rings assume x86 TSO and an invariant TSC, got {machine}")


class SpscRing:
    __slots__ = ("slots", "cursors", "mask", "capacity", "width", "producer_lock", "consumer_lock")

    def __init__(self, capacity: int, width: int) -> None:
        if capacity <= 0 or capacity & (capacity - 1):
            raise ValueError(f"ring capacity must be a power of two, got {capacity}")
        require_x86()
        self.capacity = capacity
        self.width = width
        self.mask = capacity - 1
        self.slots = aligned_zeros((capacity, width))
        self.cursors = aligned_zeros((CURSOR_WORDS,))
        self.producer_lock = threading.Lock()
        self.consumer_lock = threading.Lock()

    def head(self) -> int:
        return int(self.cursors[HEAD])

    def tail(self) -> int:
        return int(self.cursors[TAIL])

    def depth(self) -> int:
        return int(self.cursors[HEAD]) - int(self.cursors[TAIL])


@njit(**BORROW)
def ring_claim(cursors, mask) -> int:
    head = cursors[HEAD]
    if head - load_acquire(cursors, TAIL) > mask:
        return -1
    return head


@njit(**BORROW)
def ring_commit(slots, cursors, mask, head) -> None:
    row = slots[head & mask]
    row[EV_SEQ] = head
    row[EV_INGEST_TSC] = rdtsc()
    store_release(cursors, HEAD, head + 1)


@njit(**BORROW)
def ring_publish(cursors, head) -> None:
    store_release(cursors, HEAD, head + 1)


@njit(**BORROW)
def ring_published(cursors) -> int:
    return load_acquire(cursors, HEAD)


@njit(**BORROW)
def ring_release(cursors, tail) -> None:
    store_release(cursors, TAIL, tail)


@njit(**BORROW)
def ring_put(slots, cursors, mask, row) -> bool:
    """Copy one row in and publish it; False when the ring is full.

    The consumer's cursor is read only when the last value seen (kept on the producer's own line, word TAIL_SEEN) says
    the ring is full, so a publish touches no line the consumer writes. A producer uses either ring_put and
    ring_put_many or ring_claim, not a mix across a cursor rewind: the cached value only lags.
    """
    head = cursors[HEAD]
    if head - cursors[TAIL_SEEN] > mask:
        cursors[TAIL_SEEN] = load_acquire(cursors, TAIL)
        if head - cursors[TAIL_SEEN] > mask:
            return False
    slot = slots[head & mask]
    for j in range(slot.shape[0]):
        slot[j] = row[j]
    store_release(cursors, HEAD, head + 1)
    return True


@njit(**BORROW)
def ring_take(slots, cursors, mask, out) -> bool:
    """Copy the oldest published row out and release its slot; False when nothing is published."""
    tail = cursors[TAIL]
    if cursors[HEAD_SEEN] <= tail:
        cursors[HEAD_SEEN] = load_acquire(cursors, HEAD)
        if cursors[HEAD_SEEN] <= tail:
            return False
    slot = slots[tail & mask]
    for j in range(slot.shape[0]):
        out[j] = slot[j]
    store_release(cursors, TAIL, tail + 1)
    return True


@njit(**BORROW)
def ring_put_many(slots, cursors, mask, rows) -> int:
    """Copy as many leading rows in as fit and publish them with one store; returns how many."""
    head = cursors[HEAD]
    n = rows.shape[0]
    free = mask + 1 - (head - cursors[TAIL_SEEN])
    if free < n:
        cursors[TAIL_SEEN] = load_acquire(cursors, TAIL)
        free = mask + 1 - (head - cursors[TAIL_SEEN])
        n = min(n, free)
    for i in range(n):
        slot = slots[(head + i) & mask]
        for j in range(slot.shape[0]):
            slot[j] = rows[i, j]
    if n > 0:
        store_release(cursors, HEAD, head + n)
    return n


@njit(**BORROW)
def ring_take_many(slots, cursors, mask, out) -> int:
    """Copy up to len(out) published rows out and release them with one store; returns how many."""
    tail = cursors[TAIL]
    n = min(load_acquire(cursors, HEAD) - tail, out.shape[0])
    for i in range(n):
        slot = slots[(tail + i) & mask]
        for j in range(slot.shape[0]):
            out[i, j] = slot[j]
    if n > 0:
        store_release(cursors, TAIL, tail + n)
    return n
