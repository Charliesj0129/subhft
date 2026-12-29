"""The sliding-window rate limits run as plain Python, agree with the compiled limits and hold their refusals."""

from __future__ import annotations

import random

import numpy as np
import pytest

from hft_platform.hotpath import ratelimit
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)


@pytest.fixture(scope="module")
def plain(compiled_kernels):
    return load_interpreted("ratelimit").ratelimit


def clone(state):
    return state.__class__(*[a.copy() for a in state.arrays()])


def random_global(rng):
    size = rng.choice((2, 4, 8))
    soft = rng.randint(1, size)
    hard = rng.randint(soft, size)
    return soft, hard, rng.choice((0, 5, 20)), size


def test_the_global_limiter_agrees_with_the_compiled_limiter_over_random_operations(plain):
    seen = set()
    for seed in range(8):
        rng = random.Random(seed)
        soft, hard, window, size = random_global(rng)
        interpreted = plain.new_global_state(soft, hard, window, size)
        compiled = interpreted.copy()
        now = 0
        for _ in range(500):
            now += rng.choice((0, 1, 1, 3, 10, -2))
            op = rng.choice(("check", "record", "admit", "admit", "reset", "configure"))
            if op == "configure":
                args = (rng.randint(1, size), rng.randint(1, 2 * size), rng.choice((0, 5, 20)))
                plain.global_configure(interpreted, *args)
                ratelimit.global_configure(compiled, *args)
            elif op == "reset":
                plain.global_reset(interpreted)
                ratelimit.global_reset(compiled)
            else:
                got = getattr(plain, f"global_{op}")(interpreted, now)
                want = getattr(ratelimit, f"global_{op}")(compiled, now)
                assert int(got) == int(want)
                seen.add((op, int(got)))
            np.testing.assert_array_equal(interpreted, compiled)
    assert {("check", 0), ("check", 1), ("check", 2), ("record", 1), ("record", 0)} <= seen
    assert {("admit", 0), ("admit", 1), ("admit", 2)} <= seen


def test_the_global_limiter_counts_a_window_and_prunes_only_what_is_strictly_older(plain):
    for module in (plain, ratelimit):
        g = module.new_global_state(2, 3, 10)
        assert module.global_admit(g, 100) == module.RL_OK
        assert module.global_admit(g, 105) == module.RL_OK
        assert module.global_admit(g, 106) == module.RL_SOFT
        assert module.global_admit(g, 107) == module.RL_HARD
        assert module.global_check(g, 110) == module.RL_HARD
        assert module.global_check(g, 111) == module.RL_SOFT
        assert g[module.G_COUNT] == 2
        assert module.global_check(g, 115) == module.RL_SOFT
        assert g[module.G_COUNT] == 2
        assert module.global_check(g, 116) == module.RL_OK
        assert g[module.G_COUNT] == 1
        assert module.global_check(g, 117) == module.RL_OK
        assert g[module.G_COUNT] == 0


def test_the_global_limiter_never_runs_time_backward_and_refuses_a_record_into_a_full_ring(plain):
    for module in (plain, ratelimit):
        g = module.new_global_state(1, 2, 100)
        assert module.global_record(g, 50)
        assert module.global_check(g, 10) == module.RL_SOFT
        assert g[module.G_LAST] == 50
        assert module.global_record(g, 20)
        assert g[module.G_HEADER : module.G_HEADER + 2].tolist() == [50, 50]
        module.global_configure(g, 1, 9, 100)
        before = g.copy()
        assert not module.global_record(g, 60)
        np.testing.assert_array_equal(g[module.G_HEAD : module.G_COUNT + 1], before[module.G_HEAD : module.G_COUNT + 1])
        assert module.global_check(g, 60) == module.RL_HARD
        assert module.global_admit(g, 60) == module.RL_HARD
        module.global_reset(g)
        assert g[module.G_COUNT] == 0
        assert g[module.G_LAST] == 0


def test_the_global_limiter_denies_everything_when_its_ring_is_not_a_power_of_two(plain):
    for module in (plain, ratelimit):
        for words in (module.G_HEADER, module.G_HEADER + 3):
            g = np.zeros(words, dtype=np.int64)
            module.global_configure(g, 1, 1, 10)
            assert module.global_check(g, 5) == module.RL_HARD
            assert not module.global_record(g, 5)
            assert module.global_admit(g, 5) == module.RL_HARD
            assert g[module.G_COUNT] == 0


def test_the_global_limiter_state_builder_refuses_an_unusable_configuration(plain):
    for module in (plain, ratelimit):
        for args in ((0, 2, 5), (1, 0, 5), (1, 2, -1), (1, 8, 5, 4)):
            with pytest.raises(ValueError, match="invalid limits|exceeds ring size"):
                module.new_global_state(*args)
        with pytest.raises(ValueError, match="ring capacity must be positive"):
            module.new_global_state(1, 2, 5, 0)
        assert module.new_global_state(1, 5, 5).size == module.G_HEADER + 8


def symbol_scenario(rng):
    universe = rng.choice((2, 3, 5))
    max_symbols = rng.choice((0, 1, 2, 3))
    hard = rng.choice((2, 4))
    soft = rng.randint(1, hard)
    return universe, max_symbols, soft, hard, rng.choice((0, 4, 30))


def test_the_symbol_limiter_agrees_with_the_compiled_limiter_over_random_operations(plain):
    seen = set()
    for seed in range(10):
        rng = random.Random(100 + seed)
        universe, max_symbols, soft, hard, window = symbol_scenario(rng)
        state = plain.new_symbol_state(soft, hard, window, max_symbols, universe)
        compiled_state = clone(state)
        g = plain.new_global_state(rng.randint(1, 4), 4, window, 8)
        compiled_g = g.copy()
        now = 0
        for _ in range(700):
            now += rng.choice((0, 1, 1, 2, 7, 40, -3))
            sym = rng.randrange(-1, universe + 1)
            op = rng.choice(("check", "record", "admit", "admit", "admit_order", "admit_order", "reset", "configure"))
            if op == "configure":
                args = (rng.randint(1, hard), rng.randint(1, hard), rng.choice((0, 4, 30)), rng.randint(0, max_symbols))
                plain.symbol_configure(state.hdr, *args)
                ratelimit.symbol_configure(compiled_state.hdr, *args)
            elif op == "reset":
                plain.symbol_reset(state.hdr, state.slot_of, state.slots)
                ratelimit.symbol_reset(compiled_state.hdr, compiled_state.slot_of, compiled_state.slots)
            elif op == "admit_order":
                got = plain.admit_order(g, *state.arrays(), sym, now)
                want = ratelimit.admit_order(compiled_g, *compiled_state.arrays(), sym, now)
                assert int(got) == int(want)
                seen.add((op, int(got)))
            else:
                got = getattr(plain, f"symbol_{op}")(*state.arrays(), sym, now)
                want = getattr(ratelimit, f"symbol_{op}")(*compiled_state.arrays(), sym, now)
                assert int(got) == int(want)
                seen.add((op, int(got)))
            for ours, theirs in zip(state.arrays(), compiled_state.arrays(), strict=True):
                np.testing.assert_array_equal(ours, theirs)
            np.testing.assert_array_equal(g, compiled_g)
    assert {("check", 0), ("check", 1), ("check", 2), ("record", 1), ("record", 0), ("admit", 2)} <= seen
    assert {("admit_order", 0), ("admit_order", 2), ("admit_order", 3)} <= seen


def test_the_symbol_limiter_bounds_its_symbols_and_evicts_the_idle_oldest_only_after_its_window(plain):
    for module in (plain, ratelimit):
        state = module.new_symbol_state(5, 5, 10, 2, 4)
        arrays = state.arrays()
        assert module.symbol_record(*arrays, 0, 100)
        assert module.symbol_record(*arrays, 1, 101)
        assert module.symbol_check(*arrays, 2, 105) == module.RL_HARD
        assert not module.symbol_record(*arrays, 2, 105)
        assert state.hdr[module.S_NSYM] == 2
        assert module.symbol_check(*arrays, 2, 111) == module.RL_OK
        assert state.hdr[module.S_NSYM] == 1
        assert state.slot_of[0] == -1
        assert state.slot_of[1] >= 0
        assert module.symbol_admit(*arrays, 2, 112) == module.RL_OK
        assert state.hdr[module.S_NSYM] == 2


def test_the_symbol_limiter_refuses_a_symbol_outside_the_table_and_a_ring_full_of_live_entries(plain):
    for module in (plain, ratelimit):
        state = module.new_symbol_state(1, 2, 100, 2, 3, 2)
        arrays = state.arrays()
        assert module.symbol_check(*arrays, -1, 5) == module.RL_HARD
        assert module.symbol_check(*arrays, 3, 5) == module.RL_HARD
        assert not module.symbol_record(*arrays, -1, 5)
        assert not module.symbol_record(*arrays, 3, 5)
        assert module.symbol_record(*arrays, 1, 10)
        assert module.symbol_record(*arrays, 1, 11)
        module.symbol_configure(state.hdr, 1, 9, 100, 2)
        before = [a.copy() for a in arrays]
        assert not module.symbol_record(*arrays, 1, 12)
        for now, was in zip(arrays[1:], before[1:], strict=True):
            np.testing.assert_array_equal(now, was)
        assert module.symbol_check(*arrays, 1, 12) == module.RL_HARD
        assert module.symbol_admit(*arrays, 1, 12) == module.RL_HARD


def test_the_symbol_limiter_denies_everything_when_its_ring_is_not_a_power_of_two(plain):
    for module in (plain, ratelimit):
        for width in (0, 3):
            hdr = np.zeros(module.S_WORDS, dtype=np.int64)
            slot_of = np.full(2, -1, dtype=np.int64)
            slots = np.zeros((2, module.SL_WORDS), dtype=np.int64)
            ring = np.zeros((2, width), dtype=np.int64)
            module.symbol_configure(hdr, 1, 1, 10, 2)
            module.symbol_reset(hdr, slot_of, slots)
            assert module.symbol_check(hdr, slot_of, slots, ring, 0, 5) == module.RL_HARD
            assert not module.symbol_record(hdr, slot_of, slots, ring, 0, 5)
            assert module.symbol_admit(hdr, slot_of, slots, ring, 0, 5) == module.RL_HARD
            assert hdr[module.S_NSYM] == 0


def test_the_symbol_limiter_sweeps_idle_symbols_on_every_hundredth_record_even_when_that_record_is_refused(plain):
    for module in (plain, ratelimit):
        state = module.new_symbol_state(5, 5, 10, 4, 6)
        arrays = state.arrays()
        assert module.symbol_record(*arrays, 0, 1)
        assert module.symbol_record(*arrays, 1, 2)
        for tick in range(3, 100):
            assert module.symbol_record(*arrays, 2, 1000 + 20 * tick)
        assert state.hdr[module.S_CALLS] == 99
        assert state.hdr[module.S_NSYM] == 3
        assert not module.symbol_record(*arrays, 99, 2985)
        assert state.hdr[module.S_CALLS] == 100
        assert state.hdr[module.S_NSYM] == 1
        assert state.slot_of[0] == -1
        assert state.slot_of[1] == -1
        assert state.slot_of[2] >= 0


def test_the_symbol_limiter_empties_itself_when_every_symbol_is_idle_at_the_sweep(plain):
    for module in (plain, ratelimit):
        state = module.new_symbol_state(5, 5, 10, 4, 6)
        arrays = state.arrays()
        assert module.symbol_record(*arrays, 0, 1)
        assert module.symbol_record(*arrays, 1, 2)
        for _ in range(97):
            assert not module.symbol_record(*arrays, 99, 3)
        assert state.hdr[module.S_NSYM] == 2
        assert not module.symbol_record(*arrays, 99, 500)
        assert state.hdr[module.S_NSYM] == 0
        assert state.hdr[module.S_OLD] == -1
        assert state.hdr[module.S_NEW] == -1
        assert state.slot_of.tolist() == [-1] * 6


def test_symbol_admission_refuses_a_new_symbol_when_the_free_list_is_corrupt_and_records_nothing(plain):
    for module in (plain, ratelimit):
        state = module.new_symbol_state(1, 2, 100, 3, 3)
        state.hdr[module.S_FREE] = -1
        assert module.symbol_check(*state.arrays(), 0, 10) == module.RL_OK
        assert module.symbol_admit(*state.arrays(), 0, 10) == module.RL_HARD
        assert state.hdr[module.S_NSYM] == 0
        assert state.slot_of[0] == -1


def test_the_symbol_limiter_state_builder_refuses_an_unusable_configuration(plain):
    for module in (plain, ratelimit):
        for args in ((0, 2, 5, 2, 3), (1, 0, 5, 2, 3), (1, 2, -1, 2, 3), (1, 2, 5, -1, 3), (1, 2, 5, 2, 0)):
            with pytest.raises(ValueError, match="invalid limits"):
                module.new_symbol_state(*args)
        with pytest.raises(ValueError, match="exceeds ring size"):
            module.new_symbol_state(1, 8, 5, 2, 3, 4)
        empty = module.new_symbol_state(1, 2, 5, 0, 3)
        assert module.symbol_check(*empty.arrays(), 0, 1) == module.RL_HARD
        assert empty.hdr[module.S_FREE] == -1


def test_order_admission_checks_the_symbol_then_the_global_limit_and_records_both_only_when_admitted(plain):
    for module in (plain, ratelimit):
        g = module.new_global_state(2, 3, 100)
        state = module.new_symbol_state(1, 2, 100, 3, 3)
        arrays = state.arrays()
        assert module.admit_order(g, *arrays, 0, 10) == module.RL_OK
        assert module.admit_order(g, *arrays, 0, 11) == module.RL_SOFT
        assert module.admit_order(g, *arrays, 0, 12) == module.RL_DENIED_SYMBOL
        assert g[module.G_COUNT] == 2
        assert module.admit_order(g, *arrays, 1, 13) == module.RL_SOFT
        assert module.admit_order(g, *arrays, 2, 14) == module.RL_DENIED_GLOBAL
        assert g[module.G_COUNT] == 3
        assert state.slot_of[2] == -1


def test_order_admission_keeps_the_global_record_when_the_symbol_record_is_refused_afterwards(plain):
    for module in (plain, ratelimit):
        g = module.new_global_state(2, 3, 100)
        state = module.new_symbol_state(1, 2, 100, 3, 3)
        state.hdr[module.S_FREE] = -1
        assert module.admit_order(g, *state.arrays(), 0, 10) == module.RL_DENIED_SYMBOL
        assert g[module.G_COUNT] == 1
        assert state.hdr[module.S_NSYM] == 0
