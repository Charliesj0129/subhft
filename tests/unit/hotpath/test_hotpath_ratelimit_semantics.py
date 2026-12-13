"""Contracts of the compiled rate limiters that the Python limiters do not have.

The parity tests cover every decision the Python limiters make. These tests
cover the deliberate fail-closed differences (fixed ring, monotone clock,
symbol-id table, power-of-two rings) and the exact state the kernels leave
behind after a refusal.
"""

from __future__ import annotations

import numpy as np
import pytest

from hft_platform.hotpath import ratelimit as rl
from hft_platform.hotpath.ratelimit import (
    G_COUNT,
    G_HEADER,
    G_LAST,
    RL_DENIED_GLOBAL,
    RL_DENIED_SYMBOL,
    RL_HARD,
    RL_OK,
    RL_SOFT,
    S_CALLS,
    S_LAST,
    S_NSYM,
    S_OLD,
    SL_COUNT,
    SL_NEXT,
    SL_SYM,
)


def _lru(state):
    hdr, _, slots, _ = state.arrays()
    order = []
    node = int(hdr[S_OLD])
    while node >= 0:
        order.append(int(slots[node, SL_SYM]))
        node = int(slots[node, SL_NEXT])
    return order


def _snapshot(state):
    return [array.copy() for array in state.arrays()]


def test_global_check_refuses_at_hard_and_recovers_after_the_window():
    g = rl.new_global_state(2, 3, 100, capacity=4)
    assert [rl.global_admit(g, 0) for _ in range(3)] == [RL_OK, RL_OK, RL_SOFT]
    assert rl.global_admit(g, 0) == RL_HARD
    assert g[G_COUNT] == 3
    assert rl.global_check(g, 100) == RL_HARD
    assert rl.global_check(g, 101) == RL_OK
    assert g[G_COUNT] == 0


def test_global_record_refuses_a_full_ring_without_overwriting():
    g = rl.new_global_state(1, 4, 1_000, capacity=4)
    assert all(rl.global_record(g, now) for now in (10, 11, 12, 13))
    before = g.copy()
    assert not rl.global_record(g, 14)
    np.testing.assert_array_equal(g[G_HEADER:], before[G_HEADER:])
    assert g[G_COUNT] == 4
    assert rl.global_record(g, 2_000)
    assert g[G_COUNT] == 1


def test_global_hard_threshold_above_the_ring_is_clamped_to_the_ring():
    g = rl.new_global_state(1, 4, 1_000, capacity=4)
    rl.global_configure(g, 1, 1_000, 1_000)
    for now in range(4):
        assert rl.global_record(g, now)
    assert rl.global_check(g, 5) == RL_HARD


@pytest.mark.parametrize(
    ("soft", "hard", "window", "capacity"),
    [(0, 5, 10, None), (1, 0, 10, None), (1, 5, -1, None), (1, 5, 10, 0), (1, 9, 10, 8)],
)
def test_new_global_state_rejects_invalid_limits(soft, hard, window, capacity):
    with pytest.raises(ValueError):
        rl.new_global_state(soft, hard, window, capacity)


def test_global_ring_size_is_rounded_up_to_a_power_of_two():
    assert rl.new_global_state(1, 5, 10).size == G_HEADER + 8
    assert rl.new_global_state(1, 4, 10, capacity=9).size == G_HEADER + 16


def test_global_ring_that_is_not_a_power_of_two_fails_closed():
    g = np.zeros(G_HEADER + 6, dtype=np.int64)
    rl.global_configure(g, 1, 3, 10)
    assert rl.global_check(g, 0) == RL_HARD
    assert not rl.global_record(g, 0)
    assert rl.global_admit(g, 0) == RL_HARD
    assert g[G_COUNT] == 0


def test_global_time_never_runs_backward():
    g = rl.new_global_state(5, 6, 10, capacity=8)
    assert rl.global_record(g, 100)
    assert rl.global_record(g, 40)
    assert g[G_LAST] == 100
    assert g[G_HEADER : G_HEADER + 2].tolist() == [100, 100]
    assert rl.global_check(g, 20) == RL_OK
    assert g[G_LAST] == 100


def test_symbol_time_never_runs_backward():
    state = rl.new_symbol_state(5, 6, 10, 2, 2, capacity=8)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 100)
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 40)
    assert hdr[S_LAST] == 100
    assert ring[slot_of[0], :2].tolist() == [100, 100]


def test_symbol_bound_evicts_only_an_expired_oldest_symbol():
    state = rl.new_symbol_state(5, 5, 10, 2, 4)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 0)
    assert rl.symbol_record(hdr, slot_of, slots, ring, 1, 5)
    assert rl.symbol_check(hdr, slot_of, slots, ring, 2, 9) == RL_HARD
    assert _lru(state) == [0, 1]
    assert rl.symbol_check(hdr, slot_of, slots, ring, 2, 10) == RL_HARD
    assert rl.symbol_check(hdr, slot_of, slots, ring, 2, 11) == RL_OK
    assert _lru(state) == [1]
    assert slot_of[0] == -1
    assert hdr[S_NSYM] == 1
    assert rl.symbol_record(hdr, slot_of, slots, ring, 2, 11)
    assert _lru(state) == [1, 2]


def test_symbol_record_on_a_new_symbol_at_the_bound_changes_nothing():
    state = rl.new_symbol_state(5, 5, 10, 2, 4)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 0)
    assert rl.symbol_record(hdr, slot_of, slots, ring, 1, 1)
    before = _snapshot(state)
    assert not rl.symbol_record(hdr, slot_of, slots, ring, 2, 2)
    after = state.arrays()
    assert hdr[S_CALLS] == before[0][S_CALLS] + 1
    assert hdr[S_LAST] == 2
    np.testing.assert_array_equal(np.delete(after[0], [S_CALLS, S_LAST]), np.delete(before[0], [S_CALLS, S_LAST]))
    for now, was in zip(after[1:], before[1:], strict=True):
        np.testing.assert_array_equal(now, was)


def test_record_into_a_ring_full_of_live_entries_is_refused_without_overwriting():
    state = rl.new_symbol_state(1, 4, 1_000, 1, 1, capacity=4)
    hdr, slot_of, slots, ring = state.arrays()
    for now in range(4):
        assert rl.symbol_record(hdr, slot_of, slots, ring, 0, now)
    before = ring.copy()
    assert not rl.symbol_record(hdr, slot_of, slots, ring, 0, 5)
    np.testing.assert_array_equal(ring, before)
    assert slots[slot_of[0], SL_COUNT] == 4


def test_every_hundredth_record_evicts_every_expired_symbol():
    state = rl.new_symbol_state(5, 100, 10, 8, 8, capacity=128)
    hdr, slot_of, slots, ring = state.arrays()
    for sym in range(4):
        assert rl.symbol_record(hdr, slot_of, slots, ring, sym, 0)
    for _ in range(95):
        assert rl.symbol_record(hdr, slot_of, slots, ring, 4, 1_000)
    assert hdr[S_CALLS] == 99
    assert _lru(state) == [0, 1, 2, 3, 4]
    assert rl.symbol_record(hdr, slot_of, slots, ring, 4, 1_000)
    assert hdr[S_CALLS] == 100
    assert _lru(state) == [4]
    assert (slot_of[:4] == -1).all()


def test_lru_order_follows_the_last_record_not_the_last_check():
    state = rl.new_symbol_state(5, 5, 100, 3, 3)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 1)
    assert rl.symbol_record(hdr, slot_of, slots, ring, 1, 2)
    assert rl.symbol_check(hdr, slot_of, slots, ring, 0, 3) == RL_OK
    assert _lru(state) == [0, 1]
    assert rl.symbol_record(hdr, slot_of, slots, ring, 0, 4)
    assert _lru(state) == [1, 0]


@pytest.mark.parametrize("sym", [-1, 4, 99])
def test_symbol_id_outside_the_table_is_hard_and_refused(sym):
    state = rl.new_symbol_state(5, 5, 100, 3, 4)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_check(hdr, slot_of, slots, ring, sym, 1) == RL_HARD
    assert not rl.symbol_record(hdr, slot_of, slots, ring, sym, 1)
    assert rl.symbol_admit(hdr, slot_of, slots, ring, sym, 1) == RL_HARD
    assert hdr[S_NSYM] == 0
    assert (slot_of == -1).all()


def test_zero_symbol_bound_denies_every_symbol():
    state = rl.new_symbol_state(5, 5, 100, 0, 4)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.symbol_check(hdr, slot_of, slots, ring, 0, 1) == RL_HARD
    assert not rl.symbol_record(hdr, slot_of, slots, ring, 0, 1)
    assert rl.symbol_admit(hdr, slot_of, slots, ring, 0, 1) == RL_HARD


def test_symbol_ring_that_is_not_a_power_of_two_fails_closed():
    hdr = np.zeros(rl.S_WORDS, dtype=np.int64)
    slot_of = np.full(2, -1, dtype=np.int64)
    slots = np.zeros((2, rl.SL_WORDS), dtype=np.int64)
    ring = np.zeros((2, 6), dtype=np.int64)
    rl.symbol_configure(hdr, 1, 3, 10, 2)
    rl.symbol_reset(hdr, slot_of, slots)
    assert rl.symbol_check(hdr, slot_of, slots, ring, 0, 1) == RL_HARD
    assert not rl.symbol_record(hdr, slot_of, slots, ring, 0, 1)
    assert hdr[S_NSYM] == 0


def test_symbol_admit_reports_soft_then_hard_and_does_not_record_a_refusal():
    state = rl.new_symbol_state(2, 3, 100, 2, 2)
    hdr, slot_of, slots, ring = state.arrays()
    codes = [rl.symbol_admit(hdr, slot_of, slots, ring, 0, 1) for _ in range(4)]
    assert codes == [RL_OK, RL_OK, RL_SOFT, RL_HARD]
    assert slots[slot_of[0], SL_COUNT] == 3


@pytest.mark.parametrize(
    ("soft", "hard", "window", "bound", "universe", "capacity"),
    [(0, 5, 10, 1, 1, None), (1, 0, 10, 1, 1, None), (1, 5, -1, 1, 1, None)]
    + [(1, 5, 10, -1, 1, None), (1, 5, 10, 1, 0, None), (1, 9, 10, 1, 1, 8)],
)
def test_new_symbol_state_rejects_invalid_limits(soft, hard, window, bound, universe, capacity):
    with pytest.raises(ValueError):
        rl.new_symbol_state(soft, hard, window, bound, universe, capacity)


def test_admit_order_denies_the_symbol_limit_before_the_global_limit_and_records_nothing_more():
    state = rl.new_symbol_state(1, 1, 100, 3, 3)
    g = rl.new_global_state(1, 2, 100)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 0, 1) == RL_OK
    assert g[G_COUNT] == 1
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 0, 2) == RL_DENIED_SYMBOL
    assert g[G_COUNT] == 1
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 1, 3) == RL_SOFT
    assert g[G_COUNT] == 2
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 2, 4) == RL_DENIED_GLOBAL
    assert g[G_COUNT] == 2
    assert slot_of[2] == -1
    assert _lru(state) == [0, 1]


def test_admit_order_is_ok_only_when_both_limiters_are_below_soft():
    state = rl.new_symbol_state(3, 4, 100, 2, 2)
    g = rl.new_global_state(3, 4, 100)
    hdr, slot_of, slots, ring = state.arrays()
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 0, 1) == RL_OK
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 1, 2) == RL_OK
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 0, 3) == RL_OK
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 1, 4) == RL_SOFT
    assert g[G_COUNT] == 4
    assert rl.admit_order(g, hdr, slot_of, slots, ring, 1, 5) == RL_DENIED_GLOBAL
    assert g[G_COUNT] == 4
