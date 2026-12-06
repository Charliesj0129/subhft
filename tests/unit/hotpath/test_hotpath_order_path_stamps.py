"""Admission-window stamps on the compiled command ring and the consumer helper take_cmd.

Command rows are 32 words wide. emit_intents reads CMD_T0_TSC at the top of the per-intent loop (before
risk) and the writer reads CMD_DONE_TSC (t1) just before it publishes; take_cmd copies one published row
into a caller-owned row, stamps CMD_TAKE_TSC there, and releases the slot with one release store. The
consumer never writes the producer's slot, so the ring keeps CMD_TAKE_TSC at zero.
"""

from __future__ import annotations

import threading
from typing import Any

import numpy as np
import pytest
from numba import njit

from hft_platform.hotpath import layout as L
from hft_platform.hotpath import risk as R
from hft_platform.hotpath._intrinsics import cpu_relax
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.kernel import take_cmd, write_cmd
from hft_platform.hotpath.ring import HEAD, SpscRing, ring_claim, ring_publish
from tests.unit.hotpath._r47_lockstep import (
    MS,
    PRICE_SCALE,
    SYMBOL,
    ManualClock,
    clear_engine_env,
    install_clock,
    make_bidask,
    open_risk,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]

SHAPE: dict[str, Any] = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 0,
    "stale_quote_max_ticks": 10,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 8,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}

SPIN_BUDGET = 100_000_000
STAMPED = (L.CMD_T0_TSC, L.CMD_DONE_TSC, L.CMD_TAKE_TSC)


class _Rig:
    """A kernel on a manual clock with open risk; book() feeds a wide book and the kernel applies it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clear_engine_env(monkeypatch)
        self.clock = ManualClock()
        install_clock(monkeypatch, self.clock)
        self.eng = HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            SHAPE,
            manual_clock=True,
            event_capacity=1 << 6,
            command_capacity=1 << 6,
            feedback_capacity=1 << 6,
        )
        open_risk(self.eng)
        self.packer = QuotePacker(self.eng.events, self.eng.symbol_ids, self.eng.scales)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        self.eng.drain()

    def book(self, mid: int, half: int = 3) -> None:
        self.clock.advance(10 * MS)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        bids = [(mid - half - k, 3) for k in range(5)]
        asks = [(mid + half + 1 + k, 2) for k in range(5)]
        assert self.packer.push_payload(make_bidask(self.clock.wall, bids, asks))
        self.eng.drain()

    def take_all(self) -> list[tuple[int, np.ndarray]]:
        ring = self.eng.cmds
        out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
        taken: list[tuple[int, np.ndarray]] = []
        while True:
            idx = int(take_cmd(ring.slots, ring.cursors, ring.mask, out))
            if idx < 0:
                return taken
            taken.append((idx, out.copy()))


def _prepare(rig: _Rig, scenario: str) -> tuple[int, int]:
    """Put the kernel into one scenario; return the command kind it must publish and the mid of the next book."""
    if scenario == "new":
        return L.OP_NEW, 33_000
    if scenario == "reject":
        rig.eng.ctl[R.K_TRADING_ENABLED] = 0
        return L.OP_REJECT, 33_000
    if scenario == "unresolved":
        rig.eng.rk[0, R.RK_VALID] = 0
        return L.OP_REJECT, 33_000
    rig.book(33_000)
    assert [int(row[L.CMD_KIND]) for _, row in rig.take_all()] == [L.OP_NEW, L.OP_NEW]
    assert rig.eng.push_feedback(L.FBK_TRACKED, 0, v0=1, v1=1)
    if scenario == "cancel":
        return L.OP_CANCEL_SIDE, 33_001
    return L.OP_CANCEL_SIDE_STALE, 33_030


def _row(seq: int) -> np.ndarray:
    row = np.arange(L.CMD_WIDTH, dtype=np.int64) + 1000 * (seq + 1)
    row[L.CMD_TAKE_TSC] = 0
    return row


def _publish(ring: SpscRing, seq: int) -> np.ndarray:
    head = ring_claim(ring.cursors, ring.mask)
    assert head >= 0
    row = _row(seq)
    ring.slots[head & ring.mask] = row
    ring_publish(ring.cursors, head)
    return row


def test_command_row_is_32_words_and_the_stamp_columns_do_not_overlap_other_fields() -> None:
    columns = {
        name: value
        for name, value in vars(L).items()
        if name.startswith("CMD_") and name not in {"CMD_WIDTH", "CMD_VIEW_WIDTH"}
    }
    assert L.CMD_WIDTH == 32
    assert len(set(columns.values())) == len(columns)
    assert max(columns.values()) < L.CMD_WIDTH
    assert (L.CMD_DONE_TSC, L.CMD_T0_TSC, L.CMD_TAKE_TSC) == (15, 16, 17)
    assert L.CMD_VIEW_WIDTH == L.CMD_TAKE_TSC + 1


def test_engine_command_ring_slots_are_32_int64_words_when_built(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch)
    slots = rig.eng.cmds.slots
    assert rig.eng.cmds.width == L.CMD_WIDTH == slots.shape[1] == 32
    assert slots.dtype == np.int64
    assert slots.shape[1] * slots.itemsize == 256


@pytest.mark.parametrize("scenario", ["new", "reject", "unresolved", "cancel", "cancel_stale"])
def test_every_command_kind_carries_t0_then_t1_then_take_when_the_kernel_publishes_it(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    rig = _Rig(monkeypatch)
    expected_kind, mid = _prepare(rig, scenario)
    rig.book(mid)
    taken = rig.take_all()
    kinds = [int(row[L.CMD_KIND]) for _, row in taken]
    assert expected_kind in kinds
    for idx, row in taken:
        t0, t1, take = (int(row[c]) for c in STAMPED)
        assert 0 < t0 <= t1 <= take, f"{scenario} seq {idx}: t0={t0} t1={t1} take={take}"
        assert int(rig.eng.cmds.slots[idx & rig.eng.cmds.mask][L.CMD_TAKE_TSC]) == 0


def test_take_commands_views_carry_t0_and_done_stamps_and_one_shared_take_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch)
    rig.book(33_000)
    views = rig.eng.take_commands()
    assert [v.kind for v in views] == [L.OP_NEW, L.OP_NEW]
    assert all(0 < v.t0_tsc <= v.done_tsc <= v.take_tsc for v in views)
    assert len({v.take_tsc for v in views}) == 1
    assert rig.eng.cmds.depth() == 0
    assert rig.eng.take_commands() == []


def test_write_cmd_from_a_writer_without_an_intent_loop_stamps_t1_and_leaves_t0_unstamped() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    g = np.zeros(256, dtype=np.int64)
    accepted = write_cmd(
        ring.slots, ring.cursors, ring.mask, g, L.OP_NEW, 0, 0, 1_000_000, 1, 7, 7, 0, 0, 0, 0, 0, 0, 0, 0
    )
    row = ring.slots[0]
    assert accepted
    assert int(ring.cursors[HEAD]) == 1
    assert int(row[L.CMD_T0_TSC]) == 0
    assert int(row[L.CMD_DONE_TSC]) > 0
    assert int(row[L.CMD_TAKE_TSC]) == 0
    assert not row[L.CMD_VIEW_WIDTH :].any()


def test_take_cmd_copies_the_row_stamps_take_and_releases_the_slot_exactly_once() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    published = _publish(ring, 0)
    out = np.full(L.CMD_WIDTH, -7, dtype=np.int64)
    idx = take_cmd(ring.slots, ring.cursors, ring.mask, out)
    expected = published.copy()
    expected[L.CMD_TAKE_TSC] = out[L.CMD_TAKE_TSC]
    assert idx == 0
    np.testing.assert_array_equal(out, expected)
    assert out[L.CMD_TAKE_TSC] > 0
    assert (ring.head(), ring.tail()) == (1, 1)
    np.testing.assert_array_equal(ring.slots[0], published)
    again = out.copy()
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    np.testing.assert_array_equal(out, again)
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_on_an_empty_ring_returns_minus_one_and_touches_nothing() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    out = np.full(L.CMD_WIDTH, -7, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    assert (out == -7).all()
    assert (ring.head(), ring.tail()) == (0, 0)


def test_take_cmd_does_not_return_a_row_that_is_written_but_not_yet_published() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    head = ring_claim(ring.cursors, ring.mask)
    ring.slots[head & ring.mask][: L.CMD_WIDTH // 2] = 5
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    assert not out.any()
    ring.slots[head & ring.mask] = _row(0)
    ring_publish(ring.cursors, head)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == 0
    assert out[L.CMD_KIND] == _row(0)[L.CMD_KIND]
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_refuses_an_undersized_out_row_and_leaves_the_slot_published() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    published = _publish(ring, 0)
    short = np.full(L.CMD_WIDTH - 1, -7, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, short) == -2
    assert (short == -7).all()
    assert (ring.head(), ring.tail()) == (1, 0)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == 0
    assert out[L.CMD_AUX1] == published[L.CMD_AUX1]
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_refuses_a_ring_too_narrow_for_the_take_stamp_and_leaves_the_slot_published() -> None:
    ring = SpscRing(8, L.CMD_TAKE_TSC)
    head = ring_claim(ring.cursors, ring.mask)
    ring_publish(ring.cursors, head)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -2
    assert not out.any()
    assert (ring.head(), ring.tail()) == (1, 0)


def test_take_cmd_returns_rows_in_publish_order_across_the_wrap_when_the_ring_is_small() -> None:
    ring = SpscRing(4, L.CMD_WIDTH)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    for seq in range(10):
        published = _publish(ring, seq)
        assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == seq
        assert np.array_equal(out[: L.CMD_TAKE_TSC], published[: L.CMD_TAKE_TSC])
        assert np.array_equal(out[L.CMD_TAKE_TSC + 1 :], published[L.CMD_TAKE_TSC + 1 :])
    assert (ring.head(), ring.tail()) == (10, 10)


@njit(nogil=True)
def _produce_rows(slots, cursors, mask, n, spin_budget):
    """Publish n self-checking rows (word j of row i is i * 64 + j); -1 when the ring never drains."""
    for i in range(n):
        head = ring_claim(cursors, mask)
        spins = 0
        while head < 0:
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            head = ring_claim(cursors, mask)
        row = slots[head & mask]
        for j in range(row.shape[0]):
            row[j] = i * 64 + j
        row[L.CMD_TAKE_TSC] = 0
        ring_publish(cursors, head)
    return 0


@njit(nogil=True)
def _take_rows(slots, cursors, mask, n, spin_budget):
    """Take n rows; returns the number of torn, repeated, skipped or unstamped rows, or -1 on timeout."""
    out = np.zeros(slots.shape[1], dtype=np.int64)
    bad = 0
    got = 0
    spins = 0
    while got < n:
        idx = take_cmd(slots, cursors, mask, out)
        if idx < 0:
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            continue
        spins = 0
        base = out[0]
        if idx != got or base != got * 64:
            bad += 1
        for j in range(slots.shape[1]):
            if j != L.CMD_TAKE_TSC and out[j] != base + j:
                bad += 1
        if out[L.CMD_TAKE_TSC] <= 0:
            bad += 1
        got += 1
    return bad


def test_take_cmd_hands_every_row_out_once_and_whole_when_a_producer_laps_a_small_ring() -> None:
    n = 100_000
    ring = SpscRing(8, L.CMD_WIDTH)
    warm = SpscRing(8, L.CMD_WIDTH)
    assert _produce_rows(warm.slots, warm.cursors, warm.mask, 0, 1) == 0
    assert _take_rows(warm.slots, warm.cursors, warm.mask, 0, 1) == 0
    results: dict[str, int] = {}

    def produce() -> None:
        results["produced"] = int(_produce_rows(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    def consume() -> None:
        results["bad"] = int(_take_rows(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    threads = [threading.Thread(target=produce), threading.Thread(target=consume)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20.0)
    assert not any(t.is_alive() for t in threads)
    assert results == {"produced": 0, "bad": 0}
    assert (ring.head(), ring.tail()) == (n, n)
