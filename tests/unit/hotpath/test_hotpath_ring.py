"""SpscRing and the compiled ring primitives.

Capacity must be a power of two, a full ring refuses to claim (so the producer can
never overwrite an unread slot), commit stamps the slot sequence and TSC before it
publishes, and two real threads (numba nogil kernels, so no GIL) exchange a stream
with no lost, reordered or half-written slot.
"""

from __future__ import annotations

import platform
import threading
import time

import numpy as np
import pytest
from numba import njit

from hft_platform.hotpath._intrinsics import cpu_relax
from hft_platform.hotpath.layout import EV_ASK_PX, EV_BID_PX, EV_BID_QTY, EV_INGEST_TSC, EV_SEQ, EVENT_WIDTH
from hft_platform.hotpath.ring import (
    HEAD,
    TAIL,
    RingFullError,
    SpscRing,
    UnsupportedPlatformError,
    ring_claim,
    ring_commit,
    ring_publish,
    ring_published,
    ring_release,
)

SPIN_BUDGET = 100_000_000


@njit(nogil=True)
def _produce(slots, cursors, mask, n, spin_budget):
    """Write n records; returns how many claim attempts met a full ring, or -1 on spin timeout."""
    full = 0
    for i in range(n):
        head = ring_claim(cursors, mask)
        spins = 0
        while head < 0:
            full += 1
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            head = ring_claim(cursors, mask)
        row = slots[head & mask]
        row[EV_BID_PX] = i * 3 + 1
        row[EV_BID_QTY] = ~i
        row[EV_ASK_PX] = i ^ 0x5A5A5A5A
        ring_commit(slots, cursors, mask, head)
    return full


@njit(nogil=True)
def _consume(slots, cursors, mask, n, spin_budget):
    """Read n records; returns the number of bad slots (wrong seq, torn fields, overrun), or -1 on timeout."""
    tail = cursors[TAIL]
    got = 0
    bad = 0
    spins = 0
    while got < n:
        head = ring_published(cursors)
        if head == tail:
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            continue
        spins = 0
        if head - tail > mask + 1:
            bad += 1
        while tail < head and got < n:
            row = slots[tail & mask]
            if row[EV_SEQ] != got:
                bad += 1
            if row[EV_BID_PX] != got * 3 + 1 or row[EV_BID_QTY] != ~got or row[EV_ASK_PX] != (got ^ 0x5A5A5A5A):
                bad += 1
            got += 1
            tail += 1
        ring_release(cursors, tail)
    return bad


def _commit_one(ring: SpscRing, value: int) -> int:
    head = ring_claim(ring.cursors, ring.mask)
    assert head >= 0
    ring.slots[head & ring.mask][EV_BID_PX] = value
    ring_commit(ring.slots, ring.cursors, ring.mask, head)
    return head


# ---- construction ------------------------------------------------------------------------


@pytest.mark.parametrize("capacity", [0, -4, 3, 6, 12, 1000, 65_535])
def test_ring_rejects_capacity_that_is_not_a_power_of_two(capacity: int) -> None:
    with pytest.raises(ValueError, match="power of two"):
        SpscRing(capacity, EVENT_WIDTH)


@pytest.mark.parametrize("capacity", [1, 2, 8, 1024, 1 << 16])
def test_ring_accepts_power_of_two_capacity_and_masks_with_capacity_minus_one(capacity: int) -> None:
    ring = SpscRing(capacity, EVENT_WIDTH)
    assert ring.mask == capacity - 1
    assert ring.slots.shape == (capacity, EVENT_WIDTH) and ring.slots.dtype == np.int64
    assert ring.depth() == 0 and ring.head() == 0 and ring.tail() == 0


def test_ring_cursors_sit_on_separate_cache_lines() -> None:
    ring = SpscRing(8, EVENT_WIDTH)
    assert (TAIL - HEAD) * ring.cursors.itemsize >= 64


@pytest.mark.parametrize("machine", ["aarch64", "arm64", "riscv64"])
def test_ring_refuses_non_x86_platform_where_tso_is_not_guaranteed(
    monkeypatch: pytest.MonkeyPatch, machine: str
) -> None:
    monkeypatch.setattr(platform, "machine", lambda: machine)
    with pytest.raises(UnsupportedPlatformError):
        SpscRing(8, EVENT_WIDTH)


@pytest.mark.parametrize("machine", ["x86_64", "AMD64"])
def test_ring_accepts_x86_platform_names_in_any_case(monkeypatch: pytest.MonkeyPatch, machine: str) -> None:
    monkeypatch.setattr(platform, "machine", lambda: machine)
    assert SpscRing(8, EVENT_WIDTH).capacity == 8


def test_ring_full_error_is_a_runtime_error_for_callers_that_translate_a_full_claim() -> None:
    assert issubclass(RingFullError, RuntimeError)


# ---- claim / commit / release -----------------------------------------------------------------


def test_ring_claim_returns_the_next_head_and_commit_publishes_in_order() -> None:
    ring = SpscRing(8, EVENT_WIDTH)
    for expected in range(5):
        assert ring_claim(ring.cursors, ring.mask) == expected
        assert _commit_one(ring, 100 + expected) == expected
    assert ring.head() == 5 and ring.tail() == 0 and ring.depth() == 5
    assert int(ring_published(ring.cursors)) == 5


def test_ring_claim_detects_full_at_exactly_capacity_and_recovers_after_release() -> None:
    ring = SpscRing(4, EVENT_WIDTH)
    for i in range(3):
        _commit_one(ring, i)
        assert ring_claim(ring.cursors, ring.mask) == i + 1, "one slot still free"
    _commit_one(ring, 3)
    assert ring.depth() == 4
    assert ring_claim(ring.cursors, ring.mask) == -1, "full ring must refuse the claim"
    assert ring.head() == 4, "a refused claim must not move the producer cursor"
    ring_release(ring.cursors, 1)
    assert ring_claim(ring.cursors, ring.mask) == 4
    assert _commit_one(ring, 4) == 4
    assert ring_claim(ring.cursors, ring.mask) == -1


def test_ring_full_claim_does_not_overwrite_the_oldest_unread_slot() -> None:
    ring = SpscRing(4, EVENT_WIDTH)
    for i in range(4):
        _commit_one(ring, 1000 + i)
    for _ in range(3):
        assert ring_claim(ring.cursors, ring.mask) == -1
    assert [int(ring.slots[i][EV_BID_PX]) for i in range(4)] == [1000, 1001, 1002, 1003]


def test_ring_capacity_one_alternates_full_and_free() -> None:
    ring = SpscRing(1, EVENT_WIDTH)
    for i in range(5):
        assert ring_claim(ring.cursors, ring.mask) == i
        _commit_one(ring, i)
        assert ring_claim(ring.cursors, ring.mask) == -1
        ring_release(ring.cursors, i + 1)
    assert ring.depth() == 0


def test_ring_claim_after_cursor_wrap_around_still_maps_to_the_masked_slot() -> None:
    ring = SpscRing(4, EVENT_WIDTH)
    for i in range(10):
        head = _commit_one(ring, 500 + i)
        assert head == i
        assert int(ring.slots[head & ring.mask][EV_BID_PX]) == 500 + i
        ring_release(ring.cursors, i + 1)


def test_ring_commit_stamps_sequence_and_a_nondecreasing_tsc_before_publishing() -> None:
    ring = SpscRing(8, EVENT_WIDTH)
    stamps = []
    for i in range(4):
        head = _commit_one(ring, i)
        row = ring.slots[head & ring.mask]
        assert int(row[EV_SEQ]) == head
        stamps.append(int(row[EV_INGEST_TSC]))
    assert stamps[0] > 0
    assert stamps == sorted(stamps)


def test_ring_publish_advances_head_without_touching_the_slot_stamps() -> None:
    ring = SpscRing(8, EVENT_WIDTH)
    head = ring_claim(ring.cursors, ring.mask)
    ring.slots[head & ring.mask][EV_BID_PX] = 7
    ring_publish(ring.cursors, head)
    assert ring.head() == 1
    assert int(ring.slots[0][EV_SEQ]) == 0 and int(ring.slots[0][EV_INGEST_TSC]) == 0


# ---- two real threads -----------------------------------------------------------------


def _run_threads(ring: SpscRing, n: int) -> tuple[int, int]:
    """Producer on its own thread, consumer on this one. Returns (consumer bad count, producer full retries)."""
    result: dict[str, int] = {}

    def producer() -> None:
        result["full"] = int(_produce(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    thread = threading.Thread(target=producer, name="ring-producer", daemon=True)
    thread.start()
    bad = int(_consume(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))
    thread.join(20)
    assert not thread.is_alive(), "producer thread did not finish"
    return bad, result["full"]


def test_ring_delivers_every_slot_in_order_across_two_real_threads() -> None:
    ring = SpscRing(64, EVENT_WIDTH)
    n = 400_000
    bad, full = _run_threads(ring, n)
    assert bad == 0, "lost, reordered or torn slot seen by the consumer"
    assert full >= 0, "producer timed out spinning on a full ring"
    assert ring.head() == n and ring.tail() == n and ring.depth() == 0


def test_ring_of_two_slots_forces_constant_wrap_and_backpressure_without_corruption() -> None:
    ring = SpscRing(2, EVENT_WIDTH)
    n = 200_000
    bad, full = _run_threads(ring, n)
    assert bad == 0
    assert full >= 0
    assert ring.head() == n and ring.tail() == n


def test_ring_producer_stalls_at_capacity_until_the_consumer_releases() -> None:
    ring = SpscRing(8, EVENT_WIDTH)
    n = 5_000
    result: dict[str, int] = {}

    def producer() -> None:
        result["full"] = int(_produce(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    thread = threading.Thread(target=producer, name="ring-producer", daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while ring.depth() < ring.capacity and time.monotonic() < deadline:
        time.sleep(0.001)
    assert ring.depth() == ring.capacity, "producer should have filled the ring"
    # Nothing is consuming: the producer must be held at capacity, not lapping the consumer.
    time.sleep(0.02)
    assert ring.head() == ring.capacity and ring.tail() == 0
    bad = int(_consume(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))
    thread.join(20)
    assert not thread.is_alive()
    assert bad == 0
    assert result["full"] > 0, "the producer never met a full ring"
    assert ring.head() == n and ring.tail() == n
