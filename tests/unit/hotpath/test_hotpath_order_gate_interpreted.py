"""The NEW-order gate and its command writer run as plain Python, agree with the compiled gate and hold every refusal."""

from __future__ import annotations

import collections
import random

import numpy as np
import pytest

from hft_platform.hotpath import order_gate as compiled_gate
from hft_platform.hotpath.layout import (
    CMD_AUX0,
    CMD_CMD_ID,
    CMD_CREATED_NS,
    CMD_DONE_TSC,
    CMD_INTENT_ID,
    CMD_KIND,
    CMD_PRICE,
    CMD_QTY,
    CMD_SIDE,
    CMD_SYM,
    CMD_T0_TSC,
    CMD_WIDTH,
    OP_NEW,
    SIDE_BUY,
    SIDE_SELL,
)
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

BIG_LIMIT = 10**15
INT64_MAX = (1 << 63) - 1


@pytest.fixture(scope="module")
def plain(compiled_kernels):
    return load_interpreted("kernel", "order_gate")


class Rig:
    def __init__(self, module, n_sources=4, capacity=16, ring=8, baseline=0):
        self.module = module
        self.wm, self.tab, self.st = compiled_gate.new_gate_state(n_sources, capacity, baseline)
        self.cmds = np.zeros((ring, CMD_WIDTH), dtype=np.int64)
        self.cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
        self.globals_ = np.zeros(256, dtype=np.int64)

    def admit(self, src=0, intent_id=1, **overrides):
        args = {
            "halted": False,
            "risk_approved": True,
            "sym": 3,
            "side": SIDE_SELL,
            "price": 20_000,
            "qty": 2,
            "multiplier": 10,
            "limit": BIG_LIMIT,
            "created_ns": 99,
        }
        args.update(overrides)
        return int(
            self.module.admit_new(
                self.wm,
                self.tab,
                self.st,
                src,
                intent_id,
                args["halted"],
                args["risk_approved"],
                args["sym"],
                args["side"],
                args["price"],
                args["qty"],
                args["multiplier"],
                args["limit"],
                args["created_ns"],
                self.cmds,
                self.cursors,
                self.globals_,
            )
        )

    def release(self, src, intent_id):
        return int(self.module.release_terminal(self.tab, self.st, src, intent_id))

    def drain(self):
        self.cursors[TAIL] = self.cursors[HEAD]

    def state(self):
        copies = [a.copy() for a in (self.wm, self.tab, self.st, self.cmds, self.cursors)]
        copies[3][:, (CMD_T0_TSC, CMD_DONE_TSC)] = 0
        return copies


def pair(plain, **kwargs):
    return Rig(plain.order_gate, **kwargs), Rig(compiled_gate, **kwargs)


def assert_same(left, right):
    for ours, theirs in zip(left.state(), right.state(), strict=True):
        np.testing.assert_array_equal(ours, theirs)


def test_an_admitted_order_is_published_as_a_new_command_carrying_its_identity_and_source(plain):
    ours, theirs = pair(plain)
    for rig in (ours, theirs):
        assert rig.admit(src=2, intent_id=41, sym=5, side=SIDE_BUY, price=21_000, qty=3, created_ns=777) == 0
    assert_same(ours, theirs)
    row = ours.cmds[0]
    assert row[CMD_KIND] == OP_NEW
    assert (row[CMD_SYM], row[CMD_SIDE], row[CMD_PRICE], row[CMD_QTY]) == (5, SIDE_BUY, 21_000, 3)
    assert (row[CMD_INTENT_ID], row[CMD_CMD_ID], row[CMD_CREATED_NS], row[CMD_AUX0]) == (41, 41, 777, 2)
    assert row[CMD_T0_TSC] == 0
    assert row[CMD_DONE_TSC] > 0
    assert ours.st[compiled_gate.ST_EXPOSURE] == 21_000 * 10 * 3
    assert ours.st[compiled_gate.ST_OPEN] == 1
    assert ours.st[compiled_gate.ST_ADMITTED] == 1
    assert ours.wm[2] == 41


def corrupt(rig, **changes):
    for name, value in changes.items():
        setattr(rig, name, value)


REFUSALS = {
    "table_with_the_wrong_row_count": ({"tab": np.zeros((4, 16), dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "table_below_the_minimum": ({"tab": np.zeros((3, 8), dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "table_not_a_power_of_two": ({"tab": np.zeros((3, 24), dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "books_too_small": ({"st": np.zeros(4, dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "empty_ring": ({"cmds": np.zeros((0, CMD_WIDTH), dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "ring_not_a_power_of_two": ({"cmds": np.zeros((3, CMD_WIDTH), dtype=np.int64)}, {}, compiled_gate.REFUSED_INVALID),
    "negative_source": ({}, {"src": -1}, compiled_gate.REFUSED_INVALID),
    "source_beyond_the_watermarks": ({}, {"src": 4}, compiled_gate.REFUSED_INVALID),
    "zero_intent_id": ({}, {"intent_id": 0}, compiled_gate.REFUSED_INVALID),
    "intent_id_above_the_issuance_bound": ({}, {"intent_id": 1 << 62}, compiled_gate.REFUSED_INVALID),
    "negative_symbol": ({}, {"sym": -1}, compiled_gate.REFUSED_INVALID),
    "unknown_side": ({}, {"side": 2}, compiled_gate.REFUSED_INVALID),
    "zero_price": ({}, {"price": 0}, compiled_gate.REFUSED_INVALID),
    "zero_quantity": ({}, {"qty": 0}, compiled_gate.REFUSED_INVALID),
    "zero_multiplier": ({}, {"multiplier": 0}, compiled_gate.REFUSED_INVALID),
    "zero_limit": ({}, {"limit": 0}, compiled_gate.REFUSED_INVALID),
    "price_that_overflows_with_the_multiplier": (
        {},
        {"price": INT64_MAX // 10 + 1, "multiplier": 10},
        compiled_gate.REFUSED_INVALID,
    ),
    "halted": ({}, {"halted": True}, compiled_gate.REFUSED_HALT),
    "not_risk_approved": ({}, {"risk_approved": False}, compiled_gate.REFUSED_RISK),
    "exposure_already_above_the_limit": (
        {},
        {"limit": 100_000, "price": 5_000, "qty": 1},
        compiled_gate.REFUSED_LIMIT,
    ),
    "quantity_above_the_remaining_limit": ({}, {"limit": 10 * 20_000 * 3 - 1, "qty": 3}, compiled_gate.REFUSED_LIMIT),
}


@pytest.mark.parametrize("name", sorted(REFUSALS))
def test_a_refused_admission_names_its_reason_and_leaves_both_builds_untouched(plain, name):
    changes, overrides, expected = REFUSALS[name]
    ours, theirs = pair(plain, baseline=150_000 if name == "exposure_already_above_the_limit" else 0)
    for rig in (ours, theirs):
        corrupt(rig, **changes)
    before = [ours.state(), theirs.state()]
    assert ours.admit(**overrides) == expected
    assert theirs.admit(**overrides) == expected
    for rig, was in zip((ours, theirs), before, strict=True):
        for now, then in zip(rig.state(), was, strict=True):
            np.testing.assert_array_equal(now, then)
    assert ours.st[compiled_gate.ST_ADMITTED] == 0


def test_a_baseline_exposure_below_zero_refuses_every_admission(plain):
    ours, theirs = pair(plain)
    for rig in (ours, theirs):
        rig.st[compiled_gate.ST_EXPOSURE] = -1
        assert rig.admit() == compiled_gate.REFUSED_INVALID
    assert_same(ours, theirs)
    assert ours.st[compiled_gate.ST_OPEN] == 0


def test_an_id_the_watermark_forgot_is_still_refused_while_its_order_is_open(plain):
    ours, theirs = pair(plain)
    for rig in (ours, theirs):
        assert rig.admit(src=1, intent_id=9) == compiled_gate.ADMITTED
        rig.wm[1] = 0
        before = rig.state()
        assert rig.admit(src=1, intent_id=9) == compiled_gate.REFUSED_DUPLICATE
        for now, then in zip(rig.state(), before, strict=True):
            np.testing.assert_array_equal(now, then)
    assert_same(ours, theirs)


def fill_both_buckets(rig, src, intent_id):
    first, second = compiled_gate.open_buckets(rig.tab.shape[1], src, intent_id)
    filler = 1_000_000
    for base in {first, second}:
        for slot in range(base, base + compiled_gate.BUCKET):
            filler += 1
            rig.tab[compiled_gate.T_ID, slot] = filler
            rig.tab[compiled_gate.T_SRC, slot] = 3
            rig.tab[compiled_gate.T_NOTIONAL, slot] = 1


def test_an_order_whose_two_buckets_are_full_is_refused_for_capacity_and_nothing_moves(plain):
    ours, theirs = pair(plain)
    for rig in (ours, theirs):
        fill_both_buckets(rig, 0, 5)
        before = rig.state()
        assert rig.admit(src=0, intent_id=5) == compiled_gate.REFUSED_CAPACITY
        for now, then in zip(rig.state(), before, strict=True):
            np.testing.assert_array_equal(now, then)
    assert_same(ours, theirs)


def test_a_full_command_ring_undoes_the_reservation_and_a_later_retry_is_admitted(plain):
    ours, theirs = pair(plain, ring=2)
    for rig in (ours, theirs):
        assert rig.admit(intent_id=1) == compiled_gate.ADMITTED
        assert rig.admit(intent_id=2) == compiled_gate.ADMITTED
        before = rig.state()
        assert rig.admit(intent_id=3) == compiled_gate.REFUSED_RING_FULL
        for now, then in zip(rig.state(), before, strict=True):
            np.testing.assert_array_equal(now, then)
        assert rig.wm[0] == 2
        rig.drain()
        assert rig.admit(intent_id=3) == compiled_gate.ADMITTED
    assert_same(ours, theirs)
    assert ours.st[compiled_gate.ST_OPEN] == 3


def test_a_terminal_gives_the_notional_back_exactly_once_and_counts_every_stray(plain):
    ours, theirs = pair(plain, baseline=77)
    for rig in (ours, theirs):
        assert rig.admit(src=1, intent_id=8, price=10_000, qty=2, multiplier=10) == compiled_gate.ADMITTED
        assert rig.st[compiled_gate.ST_EXPOSURE] == 77 + 200_000
        assert rig.release(1, 8) == compiled_gate.RELEASED
        assert rig.st[compiled_gate.ST_EXPOSURE] == 77
        assert rig.release(1, 8) == compiled_gate.NOT_OPEN
        assert rig.release(2, 8) == compiled_gate.NOT_OPEN
        assert rig.release(-1, 8) == compiled_gate.NOT_OPEN
        assert rig.release(1, 0) == compiled_gate.NOT_OPEN
        assert rig.release(1, 1 << 62) == compiled_gate.NOT_OPEN
        assert rig.st[compiled_gate.ST_STRAY] == 5
        assert rig.st[compiled_gate.ST_OPEN] == 0
    assert_same(ours, theirs)


def test_a_terminal_reports_corrupt_books_and_changes_nothing(plain):
    cases = {
        "exposure_below_the_notional": lambda rig: rig.st.__setitem__(compiled_gate.ST_EXPOSURE, 1),
        "no_open_count": lambda rig: rig.st.__setitem__(compiled_gate.ST_OPEN, 0),
        "table_with_the_wrong_row_count": lambda rig: corrupt(rig, tab=np.zeros((4, 16), dtype=np.int64)),
        "table_below_the_minimum": lambda rig: corrupt(rig, tab=np.zeros((3, 8), dtype=np.int64)),
        "table_not_a_power_of_two": lambda rig: corrupt(rig, tab=np.zeros((3, 24), dtype=np.int64)),
        "books_too_small": lambda rig: corrupt(rig, st=np.zeros(4, dtype=np.int64)),
    }
    for name, damage in cases.items():
        ours, theirs = pair(plain)
        for rig in (ours, theirs):
            assert rig.admit(src=0, intent_id=4) == compiled_gate.ADMITTED
            damage(rig)
            before = rig.state()
            assert rig.release(0, 4) == compiled_gate.CORRUPT, name
            for now, then in zip(rig.state(), before, strict=True):
                np.testing.assert_array_equal(now, then)
        assert_same(ours, theirs)


def test_random_admissions_and_releases_leave_both_builds_in_identical_states(plain):
    outcomes = collections.Counter()
    for seed, capacity, ring in ((1, 16, 2), (2, 32, 4), (3, 16, 8)):
        rng = random.Random(seed)
        ours, theirs = pair(plain, n_sources=3, capacity=capacity, ring=ring, baseline=1_234)
        last = [0, 0, 0]
        open_orders = []
        for _ in range(1_500):
            if rng.random() < 0.35:
                ours.drain()
                theirs.drain()
            if open_orders and rng.random() < 0.25:
                src, intent_id = open_orders.pop(rng.randrange(len(open_orders)))
                if rng.random() < 0.2:
                    open_orders.append((src, intent_id))
                got, want = ours.release(src, intent_id), theirs.release(src, intent_id)
                outcomes[("release", got)] += 1
            else:
                src = rng.randrange(3)
                intent_id = last[src] + rng.choice((1, 1, 2, 5)) if rng.random() < 0.9 else rng.randrange(1, 50)
                last[src] = max(last[src], intent_id)
                kwargs = {
                    "halted": rng.random() < 0.03,
                    "risk_approved": rng.random() > 0.03,
                    "sym": rng.randrange(0, 12),
                    "side": rng.randrange(0, 2),
                    "price": rng.randrange(1, 6) * 5_000,
                    "qty": rng.randrange(1, 6),
                    "multiplier": rng.choice((10, 50, 200)),
                    "limit": rng.randrange(1_000_000, 900_000_000),
                }
                got, want = ours.admit(src, intent_id, **kwargs), theirs.admit(src, intent_id, **kwargs)
                outcomes[("admit", got)] += 1
                if got == compiled_gate.ADMITTED:
                    open_orders.append((src, intent_id))
            assert got == want
            assert_same(ours, theirs)
    assert outcomes[("admit", compiled_gate.ADMITTED)] > 300
    assert outcomes[("admit", compiled_gate.REFUSED_RING_FULL)] > 20
    assert outcomes[("admit", compiled_gate.REFUSED_CAPACITY)] > 5
    assert outcomes[("admit", compiled_gate.REFUSED_LIMIT)] > 5
    assert outcomes[("admit", compiled_gate.REFUSED_DUPLICATE)] > 20
    assert outcomes[("release", compiled_gate.RELEASED)] > 100
    assert outcomes[("release", compiled_gate.NOT_OPEN)] > 5


def test_the_reserve_only_key_table_refuses_duplicates_collisions_bad_keys_and_a_full_probe_window(plain):
    for module in (plain.order_gate, compiled_gate):
        keys = np.zeros(4, dtype=np.int64)
        assert module.check_or_reserve(keys, 1) == module.RESERVED
        assert module.check_or_reserve(keys, 5) == module.RESERVED
        assert module.check_or_reserve(keys, 9) == module.RESERVED
        assert module.check_or_reserve(keys, 3) == module.RESERVED
        assert keys.tolist() == [3, 1, 5, 9]
        assert module.check_or_reserve(keys, 5) == module.DUPLICATE
        assert module.check_or_reserve(keys, 13) == module.CAPACITY
        assert module.check_or_reserve(keys, 0) == module.INVALID_KEY
        assert module.check_or_reserve(keys, -4) == module.INVALID_KEY
        assert module.check_or_reserve(np.zeros(0, dtype=np.int64), 1) == module.CAPACITY
        wide = np.zeros(256, dtype=np.int64)
        for i in range(module.MAX_PROBES):
            assert module.check_or_reserve(wide, 1 + i * 256) == module.RESERVED
        assert module.check_or_reserve(wide, 1 + module.MAX_PROBES * 256) == module.CAPACITY
        assert np.count_nonzero(wide) == module.MAX_PROBES


def test_open_table_slots_are_inserted_found_and_cleared_in_place(plain):
    for module in (plain.order_gate, compiled_gate):
        _, tab, _ = compiled_gate.new_gate_state(2, 16)
        slot = module.open_insert(tab, 1, 7, 55)
        assert slot >= 0
        assert module.open_find(tab, 1, 7) == slot
        assert module.open_find(tab, 0, 7) == -1
        assert module.open_insert(tab, 1, 7, 99) == -2
        assert tab[module.T_NOTIONAL, slot] == 55
        module.open_clear(tab, slot)
        assert module.open_find(tab, 1, 7) == -1
        assert tab[:, slot].tolist() == [0, 0, 0]
