"""Dedup, exposure release and fail-closed capacity of the compiled NEW-order gate."""

from __future__ import annotations

import collections
import importlib.util
import pathlib

import numba
import numpy as np
import pytest

from hft_platform.hotpath import order_gate as og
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
from hft_platform.hotpath.order_gate import (
    ADMITTED,
    CORRUPT,
    NOT_OPEN,
    REFUSED_CAPACITY,
    REFUSED_DUPLICATE,
    REFUSED_HALT,
    REFUSED_INVALID,
    REFUSED_LIMIT,
    REFUSED_RING_FULL,
    REFUSED_RISK,
    RELEASED,
    ST_ADMITTED,
    ST_EXPOSURE,
    ST_OPEN,
    ST_STRAY,
    T_ID,
    T_NOTIONAL,
    T_SRC,
)
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL

pytestmark = pytest.mark.timeout(120, func_only=True)

BIG_LIMIT = 10**15


class _Gate:
    def __init__(self, module=og, n_sources=4, capacity=16, ring=8, baseline=0):
        self.module = module
        self.wm, self.tab, self.st = og.new_gate_state(n_sources, capacity, baseline)
        self.cmds = np.zeros((ring, CMD_WIDTH), dtype=np.int64)
        self.cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
        self.globals_ = np.zeros(256, dtype=np.int64)

    def admit(self, src, intent_id, **overrides):
        args = {
            "halted": False,
            "risk_approved": True,
            "sym": 3,
            "side": SIDE_SELL,
            "price": 20_000,
            "qty": 1,
            "multiplier": 10,
            "limit": BIG_LIMIT,
            "created_ns": 99,
        }
        args.update(overrides)
        return self.module.admit_new(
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

    def release(self, src, intent_id):
        return self.module.release_terminal(self.tab, self.st, src, intent_id)

    def drain(self):
        self.cursors[TAIL] = self.cursors[HEAD]

    def state(self):
        copies = [a.copy() for a in (self.wm, self.tab, self.st, self.cmds, self.cursors)]
        copies[3][:, (CMD_T0_TSC, CMD_DONE_TSC)] = 0
        return copies

    def open_orders(self):
        occupied = np.nonzero(self.tab[T_ID])[0]
        return {(int(self.tab[T_SRC, i]), int(self.tab[T_ID, i])): int(self.tab[T_NOTIONAL, i]) for i in occupied}


def _unchanged(gate, before):
    for now, was in zip(gate.state(), before, strict=True):
        np.testing.assert_array_equal(now, was)


def _load_interpreted():
    path = pathlib.Path(og.__file__)
    spec = importlib.util.spec_from_file_location("hft_platform.hotpath._order_gate_interpreted", path)
    module = importlib.util.module_from_spec(spec)
    previous = numba.config.DISABLE_JIT
    numba.config.DISABLE_JIT = 1
    try:
        spec.loader.exec_module(module)
    finally:
        numba.config.DISABLE_JIT = previous
    return module


def test_unsafe_dispatch_new_prototype_is_removed():
    assert not hasattr(og, "dispatch_new")
    assert hasattr(og, "admit_new")
    assert hasattr(og, "release_terminal")


@pytest.mark.parametrize("side", [SIDE_BUY, SIDE_SELL])
def test_admit_new_publishes_the_symbol_side_and_identity_it_was_given(side):
    gate = _Gate()
    assert gate.admit(2, 41, sym=7, side=side, price=23_456, qty=3, created_ns=123) == ADMITTED
    row = gate.cmds[0]
    assert row[CMD_KIND] == OP_NEW
    assert row[CMD_SYM] == 7
    assert row[CMD_SIDE] == side
    assert row[CMD_PRICE] == 23_456
    assert row[CMD_QTY] == 3
    assert row[CMD_INTENT_ID] == 41
    assert row[CMD_CMD_ID] == 41
    assert row[CMD_CREATED_NS] == 123
    assert row[CMD_AUX0] == 2
    assert gate.cursors[HEAD] == 1
    assert gate.wm.tolist() == [0, 0, 41, 0]
    assert gate.st[ST_ADMITTED] == 1


def test_admit_new_prices_notional_with_the_contract_multiplier_on_top_of_a_baseline():
    gate = _Gate(baseline=5)
    assert gate.admit(0, 1, price=20_000, qty=2, multiplier=10) == ADMITTED
    assert gate.st[ST_EXPOSURE] == 5 + 20_000 * 2 * 10
    assert gate.open_orders() == {(0, 1): 400_000}
    assert gate.admit(0, 2, price=20_000, qty=1, multiplier=200) == ADMITTED
    assert gate.st[ST_EXPOSURE] == 5 + 400_000 + 4_000_000
    assert gate.st[ST_OPEN] == 2


def test_admit_new_accepts_the_notional_limit_and_refuses_one_unit_above_it():
    gate = _Gate(baseline=100)
    assert gate.admit(0, 1, price=20_000, qty=2, multiplier=10, limit=400_100) == ADMITTED
    gate = _Gate(baseline=100)
    before = gate.state()
    assert gate.admit(0, 1, price=20_000, qty=2, multiplier=10, limit=400_099) == REFUSED_LIMIT
    _unchanged(gate, before)


def test_admit_new_refuses_a_replayed_id_and_every_lower_id_without_changing_state():
    gate = _Gate()
    assert gate.admit(0, 10) == ADMITTED
    before = gate.state()
    assert gate.admit(0, 10) == REFUSED_DUPLICATE
    assert gate.admit(0, 9) == REFUSED_DUPLICATE
    assert gate.admit(0, 1) == REFUSED_DUPLICATE
    _unchanged(gate, before)
    assert gate.admit(0, 11) == ADMITTED
    assert gate.cursors[HEAD] == 2


def test_admit_new_still_refuses_an_id_after_its_terminal_released_it():
    gate = _Gate()
    assert gate.admit(0, 5) == ADMITTED
    assert gate.release(0, 5) == RELEASED
    before = gate.state()
    assert gate.admit(0, 5) == REFUSED_DUPLICATE
    _unchanged(gate, before)
    assert gate.admit(0, 6) == ADMITTED


def test_release_terminal_gives_the_notional_back_exactly_once():
    gate = _Gate(baseline=7)
    assert gate.admit(1, 3, price=1_000, qty=4, multiplier=50) == ADMITTED
    assert gate.st[ST_EXPOSURE] == 7 + 200_000
    assert gate.release(1, 3) == RELEASED
    assert gate.st[ST_EXPOSURE] == 7
    assert gate.st[ST_OPEN] == 0
    assert gate.open_orders() == {}
    assert gate.release(1, 3) == NOT_OPEN
    assert gate.st[ST_EXPOSURE] == 7
    assert gate.st[ST_STRAY] == 1


@pytest.mark.parametrize(("src", "intent_id"), [(0, 99), (3, 5), (-1, 5), (0, 0), (0, -4), (0, 2**62)])
def test_release_terminal_for_an_order_that_is_not_open_changes_nothing_but_the_stray_count(src, intent_id):
    gate = _Gate()
    assert gate.admit(0, 5) == ADMITTED
    before = gate.state()
    assert gate.release(src, intent_id) == NOT_OPEN
    assert gate.st[ST_STRAY] == 1
    gate.st[ST_STRAY] = 0
    _unchanged(gate, before)


def test_release_terminal_frees_only_the_named_order():
    gate = _Gate()
    for intent_id in (1, 2, 3):
        assert gate.admit(0, intent_id, price=10_000 * intent_id) == ADMITTED
    assert gate.release(0, 2) == RELEASED
    assert gate.open_orders() == {(0, 1): 100_000, (0, 3): 300_000}
    assert gate.st[ST_EXPOSURE] == 400_000
    assert gate.st[ST_OPEN] == 2


def test_release_terminal_reports_corrupt_books_without_changing_them():
    gate = _Gate()
    assert gate.admit(0, 1) == ADMITTED
    gate.st[ST_EXPOSURE] = 1
    before = gate.state()
    assert gate.release(0, 1) == CORRUPT
    _unchanged(gate, before)


def test_sources_keep_independent_watermarks_and_open_keys():
    gate = _Gate()
    assert gate.admit(0, 7) == ADMITTED
    assert gate.admit(1, 7) == ADMITTED
    assert gate.admit(1, 7) == REFUSED_DUPLICATE
    assert gate.admit(2, 3) == ADMITTED
    assert gate.wm.tolist() == [7, 7, 3, 0]
    assert gate.release(0, 7) == RELEASED
    assert gate.open_orders().keys() == {(1, 7), (2, 3)}
    assert gate.release(0, 7) == NOT_OPEN


def test_admit_new_fails_closed_when_the_open_table_is_full_and_recovers_after_a_release():
    gate = _Gate(capacity=16, ring=32)
    for intent_id in range(1, 17):
        assert gate.admit(0, intent_id) == ADMITTED
    assert gate.st[ST_OPEN] == 16
    before = gate.state()
    assert gate.admit(0, 17) == REFUSED_CAPACITY
    _unchanged(gate, before)
    assert gate.release(0, 4) == RELEASED
    assert gate.admit(0, 17) == ADMITTED
    assert len(gate.open_orders()) == 16


def test_admit_new_refuses_when_both_buckets_of_the_key_are_full_even_with_free_slots_elsewhere():
    capacity = 64
    target = None
    colliding = []
    for intent_id in range(1, 20_000):
        first, second = og.open_buckets(capacity, 0, intent_id)
        pair = frozenset((first, second))
        if target is None:
            target = pair
        if pair == target:
            colliding.append(intent_id)
        if len(colliding) == 17:
            break
    assert len(colliding) == 17
    gate = _Gate(capacity=capacity, ring=32)
    for intent_id in colliding[:16]:
        assert gate.admit(0, intent_id) == ADMITTED
    before = gate.state()
    assert gate.admit(0, colliding[16]) == REFUSED_CAPACITY
    _unchanged(gate, before)
    assert gate.st[ST_OPEN] == 16 < capacity
    assert len(gate.open_orders()) == 16


@pytest.mark.parametrize(
    ("overrides", "src", "intent_id", "expected"),
    [
        ({"halted": True}, 0, 1, REFUSED_HALT),
        ({"risk_approved": False}, 0, 1, REFUSED_RISK),
        ({"price": 0}, 0, 1, REFUSED_INVALID),
        ({"qty": 0}, 0, 1, REFUSED_INVALID),
        ({"multiplier": 0}, 0, 1, REFUSED_INVALID),
        ({"limit": 0}, 0, 1, REFUSED_INVALID),
        ({"side": 2}, 0, 1, REFUSED_INVALID),
        ({"sym": -1}, 0, 1, REFUSED_INVALID),
        ({}, -1, 1, REFUSED_INVALID),
        ({}, 4, 1, REFUSED_INVALID),
        ({}, 0, 0, REFUSED_INVALID),
        ({}, 0, -3, REFUSED_INVALID),
        ({}, 0, 2**62, REFUSED_INVALID),
        ({"price": 2**61, "multiplier": 8}, 0, 1, REFUSED_INVALID),
        ({"price": 2**62, "qty": 4, "limit": 2**63 - 1, "multiplier": 1}, 0, 1, REFUSED_LIMIT),
        ({"price": 10, "qty": 3, "multiplier": 1, "limit": 50}, 0, 1, REFUSED_LIMIT),
    ],
)
def test_admit_new_refuses_without_changing_state(overrides, src, intent_id, expected):
    gate = _Gate(baseline=30)
    before = gate.state()
    assert gate.admit(src, intent_id, **overrides) == expected
    _unchanged(gate, before)
    assert not gate.tab.any()


def test_admit_new_refuses_a_baseline_already_above_the_limit_and_a_negative_baseline():
    gate = _Gate(baseline=60)
    before = gate.state()
    assert gate.admit(0, 1, price=10, qty=1, multiplier=1, limit=50) == REFUSED_LIMIT
    _unchanged(gate, before)
    gate.st[ST_EXPOSURE] = -1
    assert gate.admit(0, 1) == REFUSED_INVALID


def test_admit_new_refuses_a_malformed_table_or_ring():
    gate = _Gate()
    gate.tab = np.zeros((og.T_ROWS, 24), dtype=np.int64)
    assert gate.admit(0, 1) == REFUSED_INVALID
    gate = _Gate()
    gate.cmds = np.zeros((6, CMD_WIDTH), dtype=np.int64)
    assert gate.admit(0, 1) == REFUSED_INVALID
    gate = _Gate()
    gate.st = np.zeros(2, dtype=np.int64)
    assert gate.admit(0, 1) == REFUSED_INVALID
    assert gate.release(0, 1) == CORRUPT


def test_admit_new_undoes_its_reservation_when_the_command_ring_is_full_and_a_retry_succeeds():
    gate = _Gate(ring=2, baseline=11)
    assert gate.admit(0, 1) == ADMITTED
    assert gate.admit(0, 2) == ADMITTED
    before = gate.state()
    assert gate.admit(0, 3) == REFUSED_RING_FULL
    _unchanged(gate, before)
    assert gate.open_orders().keys() == {(0, 1), (0, 2)}
    assert gate.wm[0] == 2
    gate.drain()
    assert gate.admit(0, 3) == ADMITTED


@pytest.mark.parametrize(
    ("n_sources", "capacity", "baseline"),
    [(0, 16, 0), (og.MAX_SOURCES + 1, 16, 0), (1, 8, 0), (1, 24, 0), (1, 16, -1), (1, 16, 2**63)],
)
def test_new_gate_state_rejects_invalid_shapes(n_sources, capacity, baseline):
    with pytest.raises(ValueError):
        og.new_gate_state(n_sources, capacity, baseline)


class _Stream:
    def __init__(self, rng, n_sources):
        self.rng = rng
        self.n_sources = n_sources
        self.last = [0] * n_sources
        self.attempted = [[] for _ in range(n_sources)]

    def next_op(self, open_model):
        rng = self.rng
        src = int(rng.integers(0, self.n_sources))
        drain = bool(rng.random() < 0.7)
        if rng.random() < 0.6:
            roll = rng.random()
            if roll < 0.7 or not self.attempted[src]:
                intent_id = self.last[src] + int(rng.integers(1, 4))
            elif roll < 0.85:
                intent_id = self.attempted[src][int(rng.integers(0, len(self.attempted[src])))]
            else:
                intent_id = self.last[src] + int(rng.integers(1, 1_000))
            self.last[src] = max(self.last[src], intent_id)
            self.attempted[src].append(intent_id)
            return (
                "admit",
                drain,
                src,
                intent_id,
                bool(rng.random() < 0.04),
                bool(rng.random() > 0.04),
                int(rng.integers(0, 12)),
                int(rng.integers(0, 2)),
                int(rng.integers(1, 6)) * 5_000,
                int(rng.integers(1, 6)),
                int(rng.choice([10, 50, 200])),
                int(rng.integers(1_000_000, 90_000_000)),
            )
        roll = rng.random()
        if roll < 0.6 and open_model:
            keys = sorted(open_model)
            src, intent_id = keys[int(rng.integers(0, len(keys)))]
        elif roll < 0.85 and self.attempted[src]:
            intent_id = self.attempted[src][int(rng.integers(0, len(self.attempted[src])))]
        else:
            intent_id = int(rng.integers(1, 5_000))
        return ("release", drain, src, intent_id)


def _apply(gate, op):
    if op[1]:
        gate.drain()
    if op[0] == "release":
        return gate.release(op[2], op[3])
    _, _, src, intent_id, halted, approved, sym, side, price, qty, multiplier, limit = op
    return gate.admit(
        src,
        intent_id,
        halted=halted,
        risk_approved=approved,
        sym=sym,
        side=side,
        price=price,
        qty=qty,
        multiplier=multiplier,
        limit=limit,
    )


def _buckets_full(gate, src, intent_id):
    cap = gate.tab.shape[1]
    first, second = og.open_buckets(cap, src, intent_id)
    return bool(gate.tab[T_ID, first : first + 8].all() and gate.tab[T_ID, second : second + 8].all())


def _run_model(seed, steps, capacity, ring):
    n_sources = 3
    baseline = 1_234
    gate = _Gate(n_sources=n_sources, capacity=capacity, ring=ring, baseline=baseline)
    stream = _Stream(np.random.default_rng(seed), n_sources)
    ops = []
    watermark = [0] * n_sources
    open_model = {}
    admitted_ever = set()
    counts = collections.Counter()
    stray = 0
    results = []
    for number in range(steps):
        op = stream.next_op(open_model)
        ops.append(op)
        if op[1]:
            gate.drain()
        free = ring - int(gate.cursors[HEAD] - gate.cursors[TAIL])
        if op[0] == "release":
            expected = RELEASED if (op[2], op[3]) in open_model else NOT_OPEN
            actual = _apply(gate, (op[0], False) + op[2:])
            assert actual == expected, (number, op)
            if expected == RELEASED:
                del open_model[(op[2], op[3])]
            else:
                stray += 1
        else:
            _, _, src, intent_id, halted, approved, _, _, price, qty, multiplier, limit = op
            exposure = baseline + sum(open_model.values())
            notional = price * qty * multiplier
            if halted:
                expected = REFUSED_HALT
            elif not approved:
                expected = REFUSED_RISK
            elif intent_id <= watermark[src]:
                expected = REFUSED_DUPLICATE
            elif exposure > limit or exposure + notional > limit:
                expected = REFUSED_LIMIT
            else:
                expected = None
            full = _buckets_full(gate, src, intent_id)
            actual = _apply(gate, (op[0], False) + op[2:])
            if expected is None:
                if full:
                    expected = REFUSED_CAPACITY
                elif free == 0:
                    expected = REFUSED_RING_FULL
                else:
                    expected = ADMITTED
            assert actual == expected, (number, op)
            if actual == ADMITTED:
                assert (src, intent_id) not in admitted_ever
                admitted_ever.add((src, intent_id))
                open_model[(src, intent_id)] = notional
                watermark[src] = intent_id
        counts[(op[0], int(actual))] += 1
        results.append(int(actual))
        assert gate.st[ST_EXPOSURE] == baseline + sum(open_model.values())
        assert gate.st[ST_OPEN] == len(open_model)
        if number % 97 == 0:
            assert gate.open_orders() == open_model
            assert gate.wm.tolist() == watermark
    assert gate.open_orders() == open_model
    assert gate.st[ST_STRAY] == stray
    assert gate.st[ST_ADMITTED] == len(admitted_ever)
    return ops, results, gate, counts


@pytest.mark.parametrize(
    ("seed", "capacity", "ring", "needs_capacity", "needs_ring"),
    [(1, 16, 8, True, False), (2, 16, 2, True, True), (3, 32, 16, False, False), (4, 64, 4, False, False)]
    + [(5, 256, 64, False, False)],
)
def test_gate_matches_a_python_model_over_random_streams(seed, capacity, ring, needs_capacity, needs_ring):
    ops, results, gate, counts = _run_model(seed, 30_000, capacity, ring)
    assert len(results) == len(ops)
    assert counts[("admit", ADMITTED)] > 1_000
    assert counts[("admit", REFUSED_DUPLICATE)] > 100
    assert counts[("admit", REFUSED_LIMIT)] > 10
    assert counts[("admit", REFUSED_HALT)] > 10
    assert counts[("admit", REFUSED_RISK)] > 10
    assert counts[("release", RELEASED)] > 500
    assert counts[("release", NOT_OPEN)] > 100
    if needs_capacity:
        assert counts[("admit", REFUSED_CAPACITY)] > 10
    if needs_ring:
        assert counts[("admit", REFUSED_RING_FULL)] > 0


def test_interpreted_gate_matches_the_compiled_gate_bit_for_bit():
    interpreted = _load_interpreted()
    assert not hasattr(interpreted.admit_new, "py_func")
    ops, results, compiled_gate, counts = _run_model(6, 6_000, 16, 2)
    plain_gate = _Gate(module=interpreted, n_sources=3, capacity=16, ring=2, baseline=1_234)
    plain_results = [int(_apply(plain_gate, op)) for op in ops]
    assert plain_results == results
    for plain, compiled in zip(plain_gate.state(), compiled_gate.state(), strict=True):
        np.testing.assert_array_equal(plain, compiled)
    assert counts[("admit", REFUSED_CAPACITY)] > 0
    assert counts[("admit", REFUSED_RING_FULL)] > 0
