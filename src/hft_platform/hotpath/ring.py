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

from hft_platform.hotpath._intrinsics import load_acquire, rdtsc, store_release
from hft_platform.hotpath.layout import EV_INGEST_TSC, EV_SEQ

HEAD = 0
TAIL = 16
CURSOR_WORDS = 32

_X86 = {"x86_64", "amd64"}


class RingFullError(RuntimeError):
    pass


class UnsupportedPlatformError(RuntimeError):
    pass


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
        self.slots = np.zeros((capacity, width), dtype=np.int64)
        self.cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
        self.producer_lock = threading.Lock()
        self.consumer_lock = threading.Lock()

    def head(self) -> int:
        return int(self.cursors[HEAD])

    def tail(self) -> int:
        return int(self.cursors[TAIL])

    def depth(self) -> int:
        return int(self.cursors[HEAD]) - int(self.cursors[TAIL])


@njit(cache=True, nogil=True)
def ring_claim(cursors, mask) -> int:
    head = cursors[HEAD]
    if head - load_acquire(cursors, TAIL) > mask:
        return -1
    return head


@njit(cache=True, nogil=True)
def ring_commit(slots, cursors, mask, head) -> None:
    row = slots[head & mask]
    row[EV_SEQ] = head
    row[EV_INGEST_TSC] = rdtsc()
    store_release(cursors, HEAD, head + 1)


@njit(cache=True, nogil=True)
def ring_publish(cursors, head) -> None:
    store_release(cursors, HEAD, head + 1)


@njit(cache=True, nogil=True)
def ring_published(cursors) -> int:
    return load_acquire(cursors, HEAD)


@njit(cache=True, nogil=True)
def ring_release(cursors, tail) -> None:
    store_release(cursors, TAIL, tail)
