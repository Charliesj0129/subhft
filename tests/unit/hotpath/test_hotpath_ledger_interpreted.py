"""The kernel ledger runs as plain Python and agrees with the compiled arena and with PendingExposureLedger."""

from __future__ import annotations

import importlib.util
import random
from pathlib import Path

import numpy as np
import pytest

from hft_platform.hotpath import ledger as K
from hft_platform.risk.ledger_checksum import state_checksum
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

ROOT = Path(__file__).resolve().parents[3]
MAX = K.MAX_QTY
BUY, SELL = K.SIDE_BUY, K.SIDE_SELL
CAPS = {"order_capacity": 8, "bucket_capacity": 12, "deal_capacity": 64, "incident_capacity": 64}


@pytest.fixture(scope="module")
def python_ledger(compiled_kernels):
    return load_interpreted("ledger").ledger


@pytest.fixture(scope="module")
def harness(compiled_kernels):
    spec = importlib.util.spec_from_file_location("kernel_ledger_diff", ROOT / "scripts/roadmap/kernel_ledger_diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def flat(position=0):
    return [("set_spos", 0, 0, position), ("set_pos", 0, 0, position)]


def reclaim_budget_ops():
    ops = [*flat(), ("admit", 0, 0, BUY, 40, 100, 100, 0), ("mark_sent", 0, 0, BUY, 1)]
    for deal in range(1, 33):
        ops += [("observe_deal", 0, 0, BUY, 1, deal, 1), ("begin_apply", 0, 0, BUY, 1, deal)]
    return ops


SCENARIOS = {
    "capacity_exhaustion": (
        [*flat(), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
        + [("mark_sent", 0, 0, BUY, 1), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 1, SELL, 1, 10, 10, 0)],
        {**CAPS, "order_capacity": 2},
        [K.L_OK] * 5 + [K.F_ORDER_CAPACITY, K.L_REJ_POS_UNINIT],
    ),
    "reclaim_lowest_terminal_first": (
        [*flat(), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
        + [("terminal", 0, 0, BUY, 2, 1, 0), ("terminal", 0, 0, BUY, 1, 1, 0), ("admit", 0, 0, BUY, 1, 10, 10, 0)],
        {**CAPS, "order_capacity": 2},
        [K.L_OK] * 7,
    ),
    "reduce_only_crossing": (
        [
            *flat(3),
            ("admit", 0, 0, SELL, 3, 0, 0, 1),
            ("admit", 0, 0, SELL, 1, 0, 0, 1),
            ("admit", 0, 0, SELL, 1, 5, 5, 0),
        ],
        CAPS,
        [K.L_OK, K.L_OK, K.L_OK, K.L_REJ_LIMIT, K.L_OK],
    ),
    "terminal_before_deals": (
        [*flat(), ("admit", 0, 0, BUY, 5, 10, 10, 0), ("mark_sent", 0, 0, BUY, 1), ("terminal", 0, 0, BUY, 1, 1, 3)]
        + [
            ("observe_deal", 0, 0, BUY, 1, 7, 2),
            ("observe_deal", 0, 0, BUY, 1, 8, 1),
            ("observe_deal", 0, 0, BUY, 1, 9, 1),
        ],
        CAPS,
        [K.L_OK] * 7 + [K.F_DEAL_EXCEEDS],
    ),
    "duplicate_and_conflicting_deals": (
        [*flat(), ("admit", 0, 0, BUY, 5, 10, 10, 0), ("observe_deal", 0, 0, BUY, 1, 7, 2)]
        + [("observe_deal", 0, 0, BUY, 1, 7, 2), ("observe_deal", 0, 0, BUY, 1, 7, 3)],
        CAPS,
        [K.L_OK] * 4 + [K.L_NOOP, K.F_CONFLICT_DEAL],
    ),
    "overflow_at_max_position": (
        [*flat(MAX), ("admit", 0, 0, BUY, 1, MAX, MAX, 0), ("admit", 0, 1, BUY, MAX, MAX, MAX, 0)]
        + [("set_spos", 0, 1, 0), ("set_pos", 0, 1, 0), ("admit", 0, 1, BUY, MAX, MAX, MAX, 0)]
        + [("admit", 0, 1, BUY, 1, MAX, MAX, 0), ("admit", 0, 1, BUY, -1, MAX, MAX, 0)],
        CAPS,
        [
            K.L_OK,
            K.L_OK,
            K.F_ADMIT_OVERFLOW,
            K.L_REJ_POS_UNINIT,
            K.L_OK,
            K.L_OK,
            K.L_OK,
            K.F_ADMIT_OVERFLOW,
            K.F_INVALID_INT,
        ],
    ),
    "orphans": (
        [*flat(), ("orphan", 1, 1, 9, 2), ("admit", 0, 0, BUY, 1, 10, 10, 0), ("orphan", 0, 1, 10, 2)]
        + [("admit", 0, 0, BUY, 1, 10, 10, 0)],
        CAPS,
        [K.L_OK] * 5 + [K.L_REJ_FROZEN],
    ),
    "incident_capacity": (
        [*flat(), ("mark_sent", 0, 1, BUY, 5), ("admit", 0, 0, BUY, 1, 10, 10, 0)]
        + [("mark_sent", 0, 1, BUY, 6), ("admit", 0, 0, BUY, 1, 10, 10, 0)],
        {**CAPS, "incident_capacity": 1},
        [K.L_OK, K.L_OK, K.F_UNKNOWN_ORDER, K.L_OK, K.F_UNKNOWN_ORDER, K.L_REJ_FROZEN],
    ),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_scenarios_agree_with_the_python_ledger_for_both_kernels(harness, python_ledger, name):
    ops, caps, expected = SCENARIOS[name]
    got, _, python_lg = harness.run_ops(ops, python_ledger, **caps)
    want, _, compiled_lg = harness.run_ops(ops, K, **caps)
    assert got == want == expected
    np.testing.assert_array_equal(python_lg, compiled_lg)


def test_reclaim_budget_exhausted_fails_closed_on_a_large_terminal_order(harness, python_ledger):
    caps = {**CAPS, "order_capacity": 1, "incident_capacity": 1024}
    ops = reclaim_budget_ops()
    codes, _, lg = harness.run_ops(ops, python_ledger, **caps)
    assert set(codes[2:]) == {K.L_OK}
    finishes = []
    for deal in range(1, 33):
        incident = int(lg[K.ledger_deal_row(lg, deal) + K.D_INCIDENT])
        finishes.append(("finish_apply", 0, 0, BUY, 1, deal, incident))
    ops += [*finishes, ("terminal", 0, 0, BUY, 1, 1, 32), ("admit", 0, 0, BUY, 1, 100, 100, 0)]
    for module in (python_ledger, K):
        codes, _, lg = harness.run_ops(ops, module, **caps)
        assert codes[-1] == K.F_RECLAIM_BUDGET
        assert list(K.export_state(lg)["orders"]) == [1]
        assert K.ledger_frozen(lg, 0)


def test_partial_fill_applies_only_for_the_current_incident(harness, python_ledger):
    ops = [*flat(), ("admit", 0, 0, SELL, 4, 10, 10, 0), ("mark_sent", 0, 0, SELL, 1), ("ack", 0, 0, SELL, 1, 0, 0)]
    ops += [("observe_deal", 0, 0, SELL, 1, 5, 1), ("begin_apply", 0, 0, SELL, 1, 5)]
    _, _, lg = harness.run_ops(ops, python_ledger, **CAPS)
    incident = int(lg[K.H_SEQ])
    ops += [("finish_apply", 0, 0, SELL, 1, 5, incident + 1), ("finish_apply", 0, 0, SELL, 1, 5, incident)]
    ops += [
        ("begin_apply", 0, 0, SELL, 1, 5),
        ("fail_apply", 0, 0, SELL, 1, 5, incident),
        ("fail_apply", 0, 0, SELL, 1, 5, 99),
    ]
    codes, _, lg = harness.run_ops(ops, python_ledger, **CAPS)
    assert codes[-5:] == [K.L_ERR_STALE_INCIDENT, K.L_OK, K.L_NOOP, K.L_ERR_STALE_INCIDENT, K.L_ERR_STALE_INCIDENT]
    assert K.export_state(lg)["positions"][(0, 0)] == -1


def test_random_sequences_agree_with_the_python_ledger(harness, python_ledger):
    total = sum(harness.run_sequence(seed, python_ledger) for seed in range(250))
    assert total > 10_000


def perturb(lg, rng):
    """Push one value word to a boundary: the cases random sequences of small quantities never reach."""
    kind = rng.randrange(9)
    value = rng.choice((MAX, MAX - 1, 0, 1, 2, -1, K.INT64_MIN + 1))
    if kind == 0:
        lg[K.H_NEXT_ID] = rng.choice((MAX, MAX - 1))
    elif kind == 1:
        lg[K.H_INCIDENTS] = lg[K.H_CAP_INCIDENT] if rng.random() < 0.5 else value
    elif kind == 2:
        lg[K.H_DEAL_SLOTS] = lg[K.H_CAP_DEAL]
    else:
        ns, ny = int(lg[K.H_NS]), int(lg[K.H_NY])
        st, sy, side = rng.randrange(ns), rng.randrange(ny), rng.randrange(2)
        if kind in (3, 4):
            lg[K._bk(lg, st, sy, side) + rng.choice((K.BK_W, K.BK_U))] = rng.choice((MAX, MAX - 1, 0, 1))
        elif kind in (5, 6):
            lg[K._pos(lg, st, sy) + rng.choice((K.P_ACC, K.P_STR))] = value
        elif kind == 7:
            lg[K._pos(lg, st, sy) + K.P_PENDING] = rng.choice((0, 1))
        else:
            live = np.flatnonzero(lg[lg[K.H_O_OT] : lg[K.H_O_OT] + lg[K.H_CAP_ORDER] * K.O_WIDTH : K.O_WIDTH])
            if len(live):
                row = int(lg[K.H_O_OT]) + int(live[rng.randrange(len(live))]) * K.O_WIDTH
                lg[row + rng.choice((K.O_W, K.O_U, K.O_A, K.O_C, K.O_D, K.O_Q))] = rng.choice((MAX, MAX - 1, 0, 1, 2))


def test_perturbed_arenas_decide_and_mutate_identically_to_the_compiled_ledger(harness, python_ledger):
    recorded = []
    for seed in range(150):
        harness.run_sequence(seed, python_ledger, record=recorded)
    rng = random.Random(5)
    steps = 0
    codes = set()
    for caps, ops in recorded:
        compiled_lg = K.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
        python_lg = python_ledger.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
        for op in ops:
            if rng.random() < 0.12:
                state = rng.getstate()
                perturb(compiled_lg, rng)
                rng.setstate(state)
                perturb(python_lg, rng)
            got = harness.kernel_apply(python_ledger, python_lg, op)
            want = harness.kernel_apply(K, compiled_lg, op)
            assert got == want
            np.testing.assert_array_equal(python_lg, compiled_lg)
            codes.add(got[0])
            steps += 1
    assert steps > 3000
    assert {K.L_OK, K.L_NOOP, K.F_ID_EXHAUSTED, K.F_ADMIT_OVERFLOW} <= codes


def test_live_order_and_deal_rows_are_found_by_id_and_absent_ids_are_reported(python_ledger):
    for module in (python_ledger, K):
        lg = module.new_ledger(1, 1, 4, 4, 4, 4)
        module.ledger_set_strategy_position(lg, 0, 0, 0)
        module.ledger_set_position(lg, 0, 0, 0)
        assert module.ledger_order_row(lg, 1) == -1 and module.ledger_deal_row(lg, 1) == -1
        assert module.ledger_admit(lg, 0, 0, BUY, 2, 9, 9, 0) == K.L_OK
        assert module.ledger_observe_deal(lg, 0, 0, BUY, 1, 77, 1) == K.L_OK
        order_row, deal_row = module.ledger_order_row(lg, 1), module.ledger_deal_row(lg, 77)
        assert lg[order_row + K.O_ID] == 1 and lg[deal_row + K.D_ID] == 77 and lg[deal_row + K.D_QTY] == 1
        assert module.ledger_order_row(lg, 2) == -1 and module.ledger_deal_row(lg, 78) == -1


def test_reclaimable_orders_come_out_lowest_id_first_and_an_empty_heap_reports_zero(python_ledger):
    states = []
    for module in (python_ledger, K):
        lg = module.new_ledger(1, 1, 8, 8, 8, 8)
        module.ledger_set_strategy_position(lg, 0, 0, 0)
        module.ledger_set_position(lg, 0, 0, 0)
        assert module.ledger_first_eligible(lg) == 0
        for _ in range(5):
            assert module.ledger_admit(lg, 0, 0, BUY, 1, 99, 99, 0) == K.L_OK
        for oid in (4, 2, 5, 1):
            assert module.ledger_terminal(lg, 0, 0, BUY, oid, 1, 0) == K.L_OK
        assert module.ledger_first_eligible(lg) == 1
        assert module.ledger_reject_unsent(lg, 0, 0, BUY, 3) == K.L_OK
        assert module.ledger_first_eligible(lg) == 1
        states.append(lg)
    np.testing.assert_array_equal(states[0], states[1])
    assert sorted(int(i) for i in states[0][states[0][K.H_O_HEAP] : states[0][K.H_O_HEAP] + 5]) == [1, 2, 3, 4, 5]


def test_new_ledger_refuses_every_dimension_that_is_not_a_positive_int(python_ledger):
    for module in (python_ledger, K):
        for dims in (
            (0, 1),
            (1, 0),
            (1, 1, 0),
            (1, 1, 1, -1),
            (1, 1, 1, 1, 0),
            (1, 1, 1, 1, 1, 0),
            (1.0, 1),
            (True, 1),
        ):
            with pytest.raises(ValueError, match="positive integers"):
                module.new_ledger(*dims)
        lg = module.new_ledger(2, 3, 5, 6, 7, 8)
        assert lg[K.H_NS] == 2 and lg[K.H_NY] == 3 and lg[K.H_CAP_ORDER] == 5


def test_checksum_matches_the_compiled_kernel_and_the_python_reference(harness, python_ledger):
    recorded = []
    for seed in range(40):
        harness.run_sequence(seed, python_ledger, record=recorded)
    seen_nonempty = 0
    with np.errstate(over="ignore"):
        for caps, ops in recorded:
            python_lg = python_ledger.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
            assert python_ledger.ledger_checksum(python_lg) == K.ledger_checksum(python_lg)
            for op in ops:
                harness.kernel_apply(python_ledger, python_lg, op)
            got = python_ledger.ledger_checksum(python_lg)
            state = K.export_state(python_lg)
            assert got == K.ledger_checksum(python_lg) == state_checksum(state["positions"], state["buckets"])
            seen_nonempty += int(any(state["buckets"]))
    assert seen_nonempty > 10


def build_pair(harness, python_ledger, setup, caps=None):
    caps = caps or CAPS
    pair = []
    for module in (python_ledger, K):
        lg = K.new_ledger(len(harness.STRATEGIES), len(harness.SYMBOLS), **caps)
        for op in setup:
            assert harness.kernel_apply(module, lg, op)[0] == K.L_OK
        pair.append(lg)
    np.testing.assert_array_equal(pair[0], pair[1])
    return pair


def bucket(lg, side=BUY, st=0, sy=0):
    return int(K._bk(lg, st, sy, side))


def position(lg, st=0, sy=0):
    return int(K._pos(lg, st, sy))


def order(lg, oid):
    return int(K.ledger_order_row(lg, oid))


ORDER_TWO = [*flat(), ("admit", 0, 0, BUY, 2, 10, 10, 0), ("mark_sent", 0, 0, BUY, 1)]
DEAL_BEGUN = [*ORDER_TWO, ("observe_deal", 0, 0, BUY, 1, 7, 1), ("begin_apply", 0, 0, BUY, 1, 7)]
SELL_DEAL_BEGUN = [
    *flat(),
    ("admit", 0, 0, SELL, 2, 10, 10, 0),
    ("mark_sent", 0, 0, SELL, 1),
    ("observe_deal", 0, 0, SELL, 1, 7, 1),
    ("begin_apply", 0, 0, SELL, 1, 7),
]


def finishing(side):
    return lambda lg: ("finish_apply", 0, 0, side, 1, 7, int(lg[K.ledger_deal_row(lg, 7) + K.D_INCIDENT]))


BOUNDARY_CASES = {
    "ack_unbooked_overflow": (
        ORDER_TWO,
        lambda lg: lg.__setitem__(bucket(lg) + K.BK_U, MAX),
        ("ack", 0, 0, BUY, 1, 1, 1),
        K.F_AGG_OVERFLOW,
    ),
    "ack_negative_cumulative": (ORDER_TWO, lambda lg: None, ("ack", 0, 0, BUY, 1, 1, -1), K.F_INVALID_INT),
    "terminal_working_underflow": (
        ORDER_TWO,
        lambda lg: lg.__setitem__(bucket(lg) + K.BK_W, 0),
        ("terminal", 0, 0, BUY, 1, 1, 0),
        K.F_AGG_OVERFLOW,
    ),
    "terminal_negative_cumulative": (ORDER_TWO, lambda lg: None, ("terminal", 0, 0, BUY, 1, 1, -1), K.F_INVALID_INT),
    "reject_unsent_working_underflow": (
        [*flat(), ("admit", 0, 0, BUY, 2, 10, 10, 0)],
        lambda lg: lg.__setitem__(bucket(lg) + K.BK_W, 0),
        ("reject_unsent", 0, 0, BUY, 1),
        K.F_AGG_OVERFLOW,
    ),
    "observe_unbooked_overflow": (
        ORDER_TWO,
        lambda lg: lg.__setitem__(bucket(lg) + K.BK_U, MAX),
        ("observe_deal", 0, 0, BUY, 1, 7, 1),
        K.F_AGG_OVERFLOW,
    ),
    "observe_negative_quantity": (ORDER_TWO, lambda lg: None, ("observe_deal", 0, 0, BUY, 1, 7, -1), K.F_INVALID_INT),
    "finish_exceeds_unbooked": (
        DEAL_BEGUN,
        lambda lg: lg.__setitem__(order(lg, 1) + K.O_U, 0),
        finishing(BUY),
        K.F_APPLIED_EXCEEDS,
    ),
    "finish_buy_position_overflow": (
        DEAL_BEGUN,
        lambda lg: lg.__setitem__(position(lg) + K.P_ACC, MAX),
        finishing(BUY),
        K.F_INVALID_INT,
    ),
    "finish_sell_position_underflow": (
        SELL_DEAL_BEGUN,
        lambda lg: lg.__setitem__(position(lg) + K.P_STR, -MAX),
        finishing(SELL),
        K.F_INVALID_INT,
    ),
    "finish_unbooked_underflow": (
        DEAL_BEGUN,
        lambda lg: lg.__setitem__(bucket(lg) + K.BK_U, 0),
        finishing(BUY),
        K.F_AGG_OVERFLOW,
    ),
    "admit_with_exhausted_ids": (
        flat(),
        lambda lg: lg.__setitem__(K.H_NEXT_ID, MAX),
        ("admit", 0, 0, BUY, 1, 5, 5, 0),
        K.F_ID_EXHAUSTED,
    ),
    "admit_while_a_position_apply_is_open": (
        DEAL_BEGUN,
        lambda lg: None,
        ("admit", 0, 0, SELL, 1, 5, 5, 1),
        K.L_REJ_FROZEN,
    ),
}


@pytest.mark.parametrize("name", sorted(BOUNDARY_CASES))
def test_boundary_states_decide_and_mutate_identically_to_the_compiled_ledger(harness, python_ledger, name):
    setup, mutate, op, expected = BOUNDARY_CASES[name]
    python_lg, compiled_lg = build_pair(harness, python_ledger, setup)
    mutate(python_lg)
    mutate(compiled_lg)
    if callable(op):
        op = op(python_lg)
    got = harness.kernel_apply(python_ledger, python_lg, op)
    want = harness.kernel_apply(K, compiled_lg, op)
    assert got == want
    assert got[0] == expected
    np.testing.assert_array_equal(python_lg, compiled_lg)


def test_a_symbol_with_a_pending_apply_refuses_reducing_credit_on_admit(harness, python_ledger):
    op = ("admit", 0, 0, SELL, 1, 0, 0, 0)
    outcomes = {}
    for pending in (0, 1):
        pair = build_pair(harness, python_ledger, flat(2))
        for lg in pair:
            lg[position(lg) + K.P_PENDING] = pending
        got = harness.kernel_apply(python_ledger, pair[0], op)
        assert got == harness.kernel_apply(K, pair[1], op)
        np.testing.assert_array_equal(pair[0], pair[1])
        outcomes[pending] = got[0]
    assert outcomes == {0: K.L_OK, 1: K.L_REJ_LIMIT}


def test_an_orphan_deal_later_reported_by_its_order_is_adopted_and_counted_on_that_order(harness, python_ledger):
    ops = [*flat(), ("admit", 0, 0, BUY, 2, 9, 9, 0), ("mark_sent", 0, 0, BUY, 1), ("orphan", 1, 0, 9, 1)]
    ops += [("observe_deal", 0, 0, BUY, 1, 9, 1)]
    results = []
    for module in (python_ledger, K):
        codes, _, lg = harness.run_ops(ops, module)
        results.append((codes, lg))
    assert results[0][0] == results[1][0]
    assert results[0][0][-1] == K.L_OK
    np.testing.assert_array_equal(results[0][1], results[1][1])
    lg = results[0][1]
    assert int(lg[order(lg, 1) + K.O_ORPHANS]) == 1
    assert int(lg[order(lg, 1) + K.O_U]) == 1


def test_reclaim_pops_the_eligible_heap_in_id_order_across_many_evictions(harness, python_ledger):
    caps = {**CAPS, "order_capacity": 6, "bucket_capacity": 12}
    ops = list(flat())
    ops += [("admit", 0, 0, BUY, 1, 99, 99, 0) for _ in range(6)]
    ops += [("terminal", 0, 0, BUY, oid, 1, 0) for oid in (4, 6, 2, 5, 1, 3)]
    ops += [("admit", 0, 0, BUY, 1, 99, 99, 0) for _ in range(6)]
    codes, _, python_lg = harness.run_ops(ops, python_ledger, **caps)
    expected_codes, _, compiled_lg = harness.run_ops(ops, K, **caps)
    assert codes == expected_codes and set(codes) == {K.L_OK}
    np.testing.assert_array_equal(python_lg, compiled_lg)
    assert sorted(K.export_state(python_lg)["orders"]) == [7, 8, 9, 10, 11, 12]


def test_reclaim_frees_every_deal_of_the_order_it_evicts(harness, python_ledger):
    caps = {**CAPS, "order_capacity": 1, "bucket_capacity": 4, "deal_capacity": 4}
    ops = [*flat(), ("admit", 0, 0, BUY, 2, 9, 9, 0), ("mark_sent", 0, 0, BUY, 1)]
    ops += [("observe_deal", 0, 0, BUY, 1, 7, 1), ("observe_deal", 0, 0, BUY, 1, 8, 1)]
    ops += [("begin_apply", 0, 0, BUY, 1, 7), ("begin_apply", 0, 0, BUY, 1, 8)]
    _, _, lg = harness.run_ops(ops, python_ledger, **caps)
    ops += [
        ("finish_apply", 0, 0, BUY, 1, 7, int(lg[K.ledger_deal_row(lg, 7) + K.D_INCIDENT])),
        ("finish_apply", 0, 0, BUY, 1, 8, int(lg[K.ledger_deal_row(lg, 8) + K.D_INCIDENT])),
        ("terminal", 0, 0, BUY, 1, 1, 2),
    ]
    _, _, lg = harness.run_ops(ops, python_ledger, **caps)
    assert K.ledger_first_eligible(lg) == 1
    ops += [("admit", 0, 0, BUY, 1, 9, 9, 0)]
    for module in (python_ledger, K):
        codes, _, lg = harness.run_ops(ops, module, **caps)
        assert codes[-1] == K.L_OK
        state = K.export_state(lg)
        assert state["deals"] == {} and state["deal_slots"] == 0 and list(state["orders"]) == [2]
        assert state["positions"][(0, 0)] == 2


def test_deal_and_orphan_identity_conflicts_fault_and_exact_repeats_are_noops(harness, python_ledger):
    scenarios = {
        "begin_apply_for_another_orders_deal": (
            [
                *flat(),
                ("admit", 0, 0, BUY, 2, 9, 9, 0),
                ("admit", 0, 0, BUY, 2, 9, 9, 0),
                ("observe_deal", 0, 0, BUY, 1, 7, 1),
            ],
            ("begin_apply", 0, 0, BUY, 2, 7),
            K.F_UNKNOWN_DEAL,
        ),
        "orphan_repeated_exactly": ([*flat(), ("orphan", 1, 1, 9, 2)], ("orphan", 1, 1, 9, 2), K.L_NOOP),
        "orphan_repeated_with_other_quantity": (
            [*flat(), ("orphan", 1, 1, 9, 2)],
            ("orphan", 1, 1, 9, 3),
            K.F_CONFLICT_ORPHAN,
        ),
        "orphan_for_a_recorded_deal": (
            [*flat(), ("admit", 0, 0, BUY, 2, 9, 9, 0), ("observe_deal", 0, 0, BUY, 1, 7, 1)],
            ("orphan", 1, 0, 7, 1),
            K.L_NOOP,
        ),
        "orphan_for_a_recorded_deal_with_other_symbol": (
            [*flat(), ("admit", 0, 0, BUY, 2, 9, 9, 0), ("observe_deal", 0, 0, BUY, 1, 7, 1)],
            ("orphan", 1, 1, 7, 1),
            K.F_CONFLICT_ORPHAN,
        ),
    }
    for name, (setup, op, expected) in scenarios.items():
        python_lg, compiled_lg = build_pair(harness, python_ledger, setup)
        got = harness.kernel_apply(python_ledger, python_lg, op)
        assert got == harness.kernel_apply(K, compiled_lg, op), name
        assert got[0] == expected, name
        np.testing.assert_array_equal(python_lg, compiled_lg)


def test_orphan_reclaims_deal_slots_until_the_pool_has_room(harness, python_ledger):
    caps = {**CAPS, "order_capacity": 2, "deal_capacity": 2}
    ops = [*flat(), ("admit", 0, 0, BUY, 2, 9, 9, 0), ("admit", 0, 0, BUY, 1, 9, 9, 0), ("mark_sent", 0, 0, BUY, 1)]
    ops += [("mark_sent", 0, 0, BUY, 2), ("observe_deal", 0, 0, BUY, 1, 7, 1), ("observe_deal", 0, 0, BUY, 2, 8, 1)]
    _, _, lg = harness.run_ops(ops, python_ledger, **caps)
    ops += [("begin_apply", 0, 0, BUY, 1, 7), ("begin_apply", 0, 0, BUY, 2, 8)]
    _, _, lg = harness.run_ops(ops, python_ledger, **caps)
    ops += [
        ("finish_apply", 0, 0, BUY, 1, 7, int(lg[K.ledger_deal_row(lg, 7) + K.D_INCIDENT])),
        ("finish_apply", 0, 0, BUY, 2, 8, int(lg[K.ledger_deal_row(lg, 8) + K.D_INCIDENT])),
        ("terminal", 0, 0, BUY, 1, 1, 1),
        ("terminal", 0, 0, BUY, 2, 1, 1),
        ("orphan", 1, 1, 9, 1),
    ]
    for module in (python_ledger, K):
        codes, _, lg = harness.run_ops(ops, module, **caps)
        assert codes[-1] == K.L_OK
        assert K.export_state(lg)["orders"] == {} or len(K.export_state(lg)["orders"]) < 2


def test_position_setters_refuse_an_unknown_scope_a_full_table_and_the_minimum_integer(python_ledger):
    outcomes = []
    for module in (python_ledger, K):
        lg = module.new_ledger(2, 2, 2, 1, 2, 4)
        codes = [
            module.ledger_set_strategy_position(lg, 5, 0, 1),
            module.ledger_set_position(lg, 0, 7, 1),
            module.ledger_set_strategy_position(lg, 0, 0, K.INT64_MIN),
            module.ledger_set_position(lg, 0, 0, K.INT64_MIN),
            module.ledger_set_position(lg, 0, 0, 1),
            module.ledger_set_strategy_position(lg, 0, 0, 1),
            module.ledger_set_strategy_position(lg, 0, 0, 1),
            module.ledger_set_position(lg, 0, 0, 1),
            module.ledger_set_position(lg, 0, 0, 1),
            module.ledger_set_strategy_position(lg, 1, 1, 1),
            module.ledger_set_position(lg, 1, 1, 1),
        ]
        outcomes.append((codes, lg))
    assert outcomes[0][0] == outcomes[1][0]
    assert outcomes[0][0] == [
        K.F_INVALID_SCOPE,
        K.F_INVALID_SCOPE,
        K.F_INVALID_INT,
        K.F_INVALID_INT,
        K.F_MISSING_STRATEGY_POS,
        K.L_OK,
        K.F_DUP_STRATEGY_POS,
        K.L_OK,
        K.F_DUP_ACCOUNT_POS,
        K.F_POSITION_CAPACITY,
        K.F_MISSING_STRATEGY_POS,
    ]
    np.testing.assert_array_equal(outcomes[0][1], outcomes[1][1])
