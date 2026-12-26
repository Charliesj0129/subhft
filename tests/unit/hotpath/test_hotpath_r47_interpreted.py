"""The R47 kernel bodies run as plain Python, agree with the compiled kernel and with CPython's own arithmetic."""

from __future__ import annotations

import math

import numpy as np
import pytest

from hft_platform.hotpath import layout as L
from hft_platform.hotpath import r47
from hft_platform.hotpath.engine import r47_config
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

PARAMS = {
    "spread_threshold_pts": 5,
    "max_pos": 3,
    "quote_cooldown_ms": 0,
    "queue_cancel_threshold": 1.0,
    "pe_danger_threshold": 0.0,
    "toxicity_max": 9999,
    "qi_skew_threshold": 0.1,
}
TICK = 10_000
MID = 200_000_000
NOW = 1_800_000_000_000_000_000


@pytest.fixture(scope="module")
def python_r47(compiled_kernels):
    return load_interpreted("r47").r47


def pick(rng, options):
    return options[int(rng.integers(0, len(options)))]


class Rig:
    """Two identical R47 states, one per implementation."""

    def __init__(self, ib_rows=8, **overrides):
        self.cf, self.cff = r47_config({**PARAMS, **overrides})
        state = r47.new_state(1)
        state["ib"] = np.zeros((ib_rows, r47.IB_WIDTH), np.int64)
        self.sides = [
            {key: value.copy() for key, value in state.items()} | {"cf": self.cf.copy(), "cff": self.cff.copy()}
            for _ in range(2)
        ]

    def on_stats(self, modules, mid_x2, spread, imb, now):
        results = []
        for module, side in zip(modules, self.sides, strict=True):
            results.append(
                module.r47_on_stats(
                    side["st"], side["fl"], side["g"], side["cf"], side["cff"], 0, mid_x2, spread, imb, now, side["ib"]
                )
            )
        return results

    def on_features(self, modules, l1b, l1a, ppm, qflags):
        for module, side in zip(modules, self.sides, strict=True):
            module.r47_on_features(
                side["st"],
                side["fl"],
                side["g"],
                side["cf"],
                side["cff"],
                side["pe_q"],
                side["pe_dq"],
                side["pe_cnt"],
                side["pe_tab"],
                0,
                l1b,
                l1a,
                ppm,
                qflags,
            )

    def on_tick(self, modules, direction, volume):
        for module, side in zip(modules, self.sides, strict=True):
            module.r47_on_tick(side["st"], side["fl"], side["cff"], 0, direction, volume)

    def same(self):
        for key in self.sides[0]:
            np.testing.assert_array_equal(self.sides[0][key], self.sides[1][key], err_msg=key)

    @property
    def python(self):
        return self.sides[0]


@pytest.mark.parametrize(
    ("x", "y"),
    [
        (-10.6, 0.7),
        (-2.1938145353255925, 0.7),
        (0.0, -100.0),
        (0.0, 100.0),
        (7.0, 3.0),
        (-7.0, 3.0),
        (7.0, -3.0),
        (0.3, 0.1),
    ],
)
def test_float_floor_division_matches_cpython(python_r47, x, y):
    got = python_r47.py_float_floordiv(x, y)
    assert got == x // y
    assert math.copysign(1.0, got) == math.copysign(1.0, x // y)
    assert r47.py_float_floordiv(x, y) == got


def test_float_floor_division_matches_cpython_on_random_operands(python_r47):
    rng = np.random.default_rng(3)
    for _ in range(2000):
        x = float(rng.uniform(-50, 50)) if rng.random() < 0.5 else float(rng.integers(-500, 500)) / 7.0
        y = pick(rng, [100.0, -100.0, 0.7, -0.7, 3.0, 0.1])
        assert python_r47.py_float_floordiv(x, y) == x // y


@pytest.mark.parametrize("x", [0.5, 1.5, 2.5, 3.5, -0.5, -1.5, -2.5, 0.49, 0.51, 2.0, -3.0, 1234567.5, 1234568.5])
def test_round_half_even_matches_cpython_round(python_r47, x):
    assert python_r47.py_round_half_even(x) == round(x)
    assert r47.py_round_half_even(x) == round(x)


def test_intent_rows_that_do_not_fit_latch_a_fault_and_leave_the_count_alone(python_r47):
    for module in (python_r47, r47):
        ib = np.zeros((2, r47.IB_WIDTH), np.int64)
        g = np.zeros(r47.G_WIDTH, np.int64)
        assert module.push_ib(ib, g, 0, r47.IBK_NEW, L.SIDE_BUY, 123, 4) == 1
        assert ib[0].tolist() == [r47.IBK_NEW, L.SIDE_BUY, 123, 4]
        assert module.push_ib(ib, g, 2, r47.IBK_NEW, L.SIDE_BUY, 1, 1) == 2
        assert module.push_ib(ib, g, -1, r47.IBK_NEW, L.SIDE_BUY, 1, 1) == -1
        assert g[r47.G_FAULT] == 2
        assert ib[1].tolist() == [0, 0, 0, 0]


def test_random_quote_decisions_match_the_compiled_kernel(python_r47):
    rng = np.random.default_rng(11)
    kinds = set()
    for case in range(1500):
        rig = Rig(ib_rows=pick(rng, [1, 2, 3, 8]), quote_cooldown_ms=pick(rng, [0, 5]))
        mid = MID + pick(rng, [-60, -10, 0, 10, 60]) * TICK if case % 7 else 3 * TICK
        last_bid = pick(rng, [0, mid + pick(rng, [-50, -4, 0, 3]) * TICK])
        last_ask = pick(rng, [0, mid + pick(rng, [-3, 0, 4, 50]) * TICK])
        for side in rig.sides:
            side["st"][0, r47.ST_LAST_BID] = last_bid
            side["st"][0, r47.ST_LAST_ASK] = last_ask
        draw = np.random.default_rng(case)
        for side in rig.sides:
            st, fl, g = side["st"], side["fl"], side["g"]
            r = np.random.default_rng(case)
            st[0, r47.ST_TRK_B] = int(r.integers(0, 2))
            st[0, r47.ST_TRK_S] = int(r.integers(0, 2))
            st[0, r47.ST_PEND_B] = int(r.integers(0, 3))
            st[0, r47.ST_PEND_S] = int(r.integers(0, 3))
            st[0, r47.ST_POS_SET] = int(r.integers(0, 2))
            st[0, r47.ST_POS] = int(r.integers(-4, 5))
            st[0, r47.ST_CTX_POS] = int(r.integers(-2, 3))
            st[0, r47.ST_LAST_Q_NS] = pick(r, [0, NOW - 1_000_000, NOW - 10_000_000])
            st[0, r47.ST_MFG_WARM] = int(r.integers(0, 2))
            st[0, r47.ST_PE_WARM] = int(r.integers(0, 2))
            fl[0, r47.FL_MFG_Z] = pick(r, [0.0, 5.0])
            fl[0, r47.FL_MFG_EMA] = pick(r, [-2.0, 0.0, 2.0])
            fl[0, r47.FL_PE_H] = pick(r, [0.2, 1.0])
            g[r47.G_QIW_B] = int(r.integers(0, 3))
            g[r47.G_QIW_S] = int(r.integers(0, 3))
        spread = pick(draw, [0, TICK, 3 * TICK, 5 * TICK, 6 * TICK, 12 * TICK])
        mid_x2 = 2 * mid + pick(draw, [0, 0, 1])
        imb = pick(draw, [-1.0, -0.4, 0.0, 0.25, 1.0])
        got, want = rig.on_stats((python_r47, r47), mid_x2, spread, imb, NOW)
        assert got == want
        rig.same()
        kinds.update(int(row) for row in rig.python["ib"][: int(got), r47.IB_KIND])
    assert kinds == {r47.IBK_NEW, r47.IBK_CANCEL, r47.IBK_CANCEL_STALE}


def test_a_book_without_a_valid_mid_or_spread_produces_no_intent(python_r47):
    rig = Rig()
    assert rig.on_stats((python_r47, r47), 0, TICK, 0.0, NOW) == [0, 0]
    assert rig.on_stats((python_r47, r47), 2 * MID, 0, 0.0, NOW) == [0, 0]
    assert rig.python["g"][r47.G_STATS] == 2 and rig.python["g"][r47.G_QUOTES] == 0
    rig.same()


def test_stale_quotes_are_cancelled_on_the_side_that_is_tracked_and_cleared(python_r47):
    rig = Rig()
    for side in rig.sides:
        st = side["st"]
        st[0, r47.ST_LAST_BID], st[0, r47.ST_LAST_ASK] = MID - 4 * TICK, MID + 4 * TICK
        st[0, r47.ST_TRK_B], st[0, r47.ST_TRK_S] = 1, 1
    assert rig.on_stats((python_r47, r47), 2 * MID, TICK, 0.0, NOW) == [2, 2]
    rig.same()
    assert rig.python["ib"][:2].tolist() == [
        [r47.IBK_CANCEL_STALE, L.SIDE_BUY, 0, 0],
        [r47.IBK_CANCEL_STALE, L.SIDE_SELL, 0, 0],
    ]
    assert rig.python["st"][0, [r47.ST_TRK_B, r47.ST_TRK_S, r47.ST_LAST_BID, r47.ST_LAST_ASK]].tolist() == [0] * 4


def test_a_far_quote_with_no_tracked_order_is_left_alone_and_stale_checks_can_be_switched_off(python_r47):
    for params, last_bid in (({}, MID - 4 * TICK), ({"stale_quote_max_ticks": 0}, MID - 400 * TICK)):
        rig = Rig(**params)
        for side in rig.sides:
            side["st"][0, r47.ST_LAST_BID] = last_bid
            side["st"][0, r47.ST_TRK_B] = 1 if params else 0
        got = rig.on_stats((python_r47, r47), 2 * MID, TICK, 0.0, NOW)
        assert got == [0, 0]
        rig.same()
        assert rig.python["st"][0, r47.ST_LAST_BID] == last_bid
        assert rig.python["g"][r47.G_SPREAD_BLK] == 1


def test_a_stale_cancel_with_no_room_at_all_keeps_both_orders_tracked(python_r47):
    rig = Rig(ib_rows=0)
    for side in rig.sides:
        st = side["st"]
        st[0, r47.ST_LAST_BID], st[0, r47.ST_LAST_ASK] = MID - 4 * TICK, MID + 4 * TICK
        st[0, r47.ST_TRK_B], st[0, r47.ST_TRK_S] = 1, 1
    assert rig.on_stats((python_r47, r47), 2 * MID, TICK, 0.0, NOW) == [0, 0]
    rig.same()
    assert rig.python["st"][0, [r47.ST_TRK_B, r47.ST_TRK_S]].tolist() == [1, 1]
    assert rig.python["g"][r47.G_FAULT] == 2


def test_a_stale_cancel_that_does_not_fit_keeps_the_order_tracked_and_latches_a_fault(python_r47):
    rig = Rig(ib_rows=1)
    for side in rig.sides:
        st = side["st"]
        st[0, r47.ST_LAST_BID], st[0, r47.ST_LAST_ASK] = MID - 4 * TICK, MID + 4 * TICK
        st[0, r47.ST_TRK_B], st[0, r47.ST_TRK_S] = 1, 1
    assert rig.on_stats((python_r47, r47), 2 * MID, TICK, 0.0, NOW) == [1, 1]
    rig.same()
    assert rig.python["st"][0, r47.ST_TRK_B] == 0 and rig.python["st"][0, r47.ST_TRK_S] == 1
    assert rig.python["g"][r47.G_FAULT] == 1


def test_a_quote_below_the_price_scale_is_counted_and_dropped(python_r47):
    rig = Rig()
    assert rig.on_stats((python_r47, r47), 2 * 3 * TICK, 6 * TICK, 0.0, NOW) == [0, 0]
    assert rig.python["g"][r47.G_NONPOS] == 1 and rig.python["g"][r47.G_QUOTES] == 0
    rig.same()


@pytest.mark.parametrize(("ema", "widened"), [(2.0, "ask"), (-2.0, "bid"), (0.0, "none")])
def test_a_one_sided_flow_widens_the_side_it_leans_on(python_r47, ema, widened):
    plain, skewed = Rig(), Rig()
    for side in skewed.sides:
        side["st"][0, r47.ST_MFG_WARM] = 1
        side["fl"][0, r47.FL_MFG_Z] = 5.0
        side["fl"][0, r47.FL_MFG_EMA] = ema
    assert plain.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [2, 2]
    assert skewed.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [2, 2]
    skewed.same()
    plain_bid, plain_ask = plain.python["ib"][0, r47.IB_PRICE], plain.python["ib"][1, r47.IB_PRICE]
    bid, ask = skewed.python["ib"][0, r47.IB_PRICE], skewed.python["ib"][1, r47.IB_PRICE]
    assert skewed.python["g"][r47.G_MFG_SKEWED] == 1
    assert (bid < plain_bid, ask > plain_ask) == {"ask": (False, True), "bid": (True, False), "none": (False, False)}[
        widened
    ]


def test_a_quote_inside_the_cooldown_is_not_regenerated(python_r47):
    rig = Rig(quote_cooldown_ms=5)
    for side in rig.sides:
        side["st"][0, r47.ST_LAST_Q_NS] = NOW - 1_000_000
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [0, 0]
    assert rig.python["g"][r47.G_QUOTES] == 0
    rig.same()
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW + 5_000_000) == [2, 2]
    rig.same()


def moved_quote_rig(rows):
    rig = Rig(ib_rows=rows)
    for side in rig.sides:
        st = side["st"]
        st[0, r47.ST_LAST_BID], st[0, r47.ST_LAST_ASK] = MID - 2 * TICK, MID + 2 * TICK
        st[0, r47.ST_TRK_B], st[0, r47.ST_TRK_S] = 1, 1
    return rig


def test_a_moved_quote_cancels_the_tracked_order_and_quotes_again(python_r47):
    rig = moved_quote_rig(8)
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [4, 4]
    rig.same()
    assert rig.python["ib"][:4, r47.IB_KIND].tolist() == [r47.IBK_CANCEL, r47.IBK_CANCEL, r47.IBK_NEW, r47.IBK_NEW]
    assert rig.python["st"][0, [r47.ST_TRK_B, r47.ST_TRK_S, r47.ST_PEND_B, r47.ST_PEND_S]].tolist() == [0, 0, 1, 1]
    assert rig.python["g"][r47.G_FAULT] == 0


def test_a_moved_quote_that_does_not_fit_keeps_its_cancel_and_holds_no_pending_slot(python_r47):
    rig = moved_quote_rig(2)
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [2, 2]
    rig.same()
    assert rig.python["ib"][:2, r47.IB_KIND].tolist() == [r47.IBK_CANCEL, r47.IBK_CANCEL]
    assert rig.python["st"][0, [r47.ST_PEND_B, r47.ST_PEND_S, r47.ST_LAST_Q_NS]].tolist() == [0, 0, 0]
    assert rig.python["g"][r47.G_FAULT] == 2 and rig.python["g"][r47.G_QUOTES] == 0


def test_a_quote_that_is_unchanged_leaves_the_tracked_order_alone(python_r47):
    rig = Rig()
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [2, 2]
    bid, ask = rig.python["ib"][0, r47.IB_PRICE], rig.python["ib"][1, r47.IB_PRICE]
    for side in rig.sides:
        side["st"][0, r47.ST_TRK_B], side["st"][0, r47.ST_TRK_S] = 1, 1
        side["st"][0, r47.ST_PEND_B], side["st"][0, r47.ST_PEND_S] = 0, 0
        side["st"][0, r47.ST_LAST_Q_NS] = 0
    assert rig.on_stats((python_r47, r47), 2 * MID, 6 * TICK, 0.0, NOW) == [0, 0]
    rig.same()
    assert (bid, ask) == (rig.python["st"][0, r47.ST_LAST_BID], rig.python["st"][0, r47.ST_LAST_ASK])
    assert rig.python["st"][0, [r47.ST_TRK_B, r47.ST_TRK_S]].tolist() == [1, 1]


def test_feature_stream_matches_the_compiled_kernel_through_a_full_pattern_window(python_r47):
    rng = np.random.default_rng(5)
    rig = Rig()
    for step in range(320):
        l1b, l1a = int(rng.integers(0, 12)), int(rng.integers(0, 12))
        ppm = int(rng.integers(-1_000_000, 1_000_001))
        qflags = pick(rng, [0, 0, 0, 0, r47.QUALITY_PARTIAL, 1, 2, 8, 11])
        rig.on_features((python_r47, r47), l1b, l1a, ppm, qflags)
        rig.same()
    state, g = rig.python["st"], rig.python["g"]
    assert state[0, r47.ST_PE_DQLEN] == r47.PE_WINDOW and state[0, r47.ST_PE_WARM] == 1
    assert rig.python["pe_cnt"][0].sum() == r47.PE_WINDOW
    assert g[r47.G_QI_WIDENED] > 0
    assert rig.python["fl"][0, r47.FL_PE_H] > 0.0


def test_a_corrupt_feature_row_changes_nothing(python_r47):
    rig = Rig()
    rig.on_features((python_r47, r47), 5, 1, 400_000, 1)
    rig.same()
    assert rig.python["st"][0, r47.ST_PE_QLEN] == 0 and rig.python["g"][r47.G_QI_WIDENED] == 0


@pytest.mark.parametrize(("l1b", "l1a", "slot"), [(9, 1, r47.G_QIW_S), (1, 9, r47.G_QIW_B), (5, 5, None), (0, 0, None)])
def test_depth_imbalance_widens_the_thin_side_by_the_configured_ticks(python_r47, l1b, l1a, slot):
    rig = Rig(qi_widen_ticks=2)
    rig.on_features((python_r47, r47), l1b, l1a, 0, 0)
    rig.same()
    widen = rig.python["g"][[r47.G_QIW_B, r47.G_QIW_S]].tolist()
    expected = [0, 0] if slot is None else [2 if slot == r47.G_QIW_B else 0, 2 if slot == r47.G_QIW_S else 0]
    assert widen == expected


def test_tick_flow_warms_after_two_hundred_directional_ticks_and_matches_the_compiled_kernel(python_r47):
    rng = np.random.default_rng(9)
    rig = Rig()
    for step in range(260):
        rig.on_tick((python_r47, r47), pick(rng, [1, 1, 1, -1, 0]), pick(rng, [0, 1, 3]))
        rig.same()
    assert rig.python["st"][0, r47.ST_MFG_WARM] == 1
    assert rig.python["st"][0, r47.ST_MFG_COUNT] > r47.MFG_WARM_COUNT
    assert rig.python["fl"][0, r47.FL_MFG_Z] > 0.0


def test_gap_resets_every_symbol_and_the_queue_widening(python_r47):
    results = []
    for module in (python_r47, r47):
        state = r47.new_state(2)
        st, fl, g = state["st"], state["fl"], state["g"]
        st[:, :] = 7
        fl[:, :] = 0.5
        state["pe_cnt"][:, :] = 3
        g[r47.G_QIW_B] = g[r47.G_QIW_S] = 2
        module.r47_on_gap(st, fl, g, state["pe_q"], state["pe_dq"], state["pe_cnt"])
        results.append(state)
    for key in results[0]:
        np.testing.assert_array_equal(results[0][key], results[1][key], err_msg=key)
    state = results[0]
    assert state["st"][1, r47.ST_ENABLED] == 7 and state["st"][1, r47.ST_LAST_BID] == 0
    assert state["fl"][1].tolist() == [1.0, 0.0, 1.0, 0.0]
    assert not state["pe_cnt"].any() and state["g"][r47.G_QIW_B] == state["g"][r47.G_QIW_S] == 0


def test_fills_terminals_and_risk_feedback_move_the_position_and_pending_counters(python_r47):
    for module in (python_r47, r47):
        st = np.zeros((1, r47.ST_WIDTH), np.int64)
        st[0, r47.ST_PEND_B], st[0, r47.ST_PEND_S] = 2, 3
        st[0, r47.ST_LAST_Q_NS] = 99
        module.r47_on_fill(st, 0, L.SIDE_BUY, 1)
        assert st[0, [r47.ST_POS, r47.ST_POS_SET, r47.ST_PEND_B, r47.ST_LAST_Q_NS]].tolist() == [1, 1, 1, 99]
        module.r47_on_fill(st, 0, L.SIDE_SELL, 5)
        assert st[0, [r47.ST_POS, r47.ST_PEND_S, r47.ST_LAST_Q_NS]].tolist() == [-4, 0, 99]
        module.r47_on_terminal(st, 0, L.SIDE_BUY, 7)
        module.r47_on_terminal(st, 0, L.SIDE_SELL, -3)
        assert st[0, [r47.ST_PEND_B, r47.ST_PEND_S, r47.ST_LAST_Q_NS]].tolist() == [0, 0, 99]
        module.r47_on_fill(st, 0, L.SIDE_BUY, 0)
        assert st[0, r47.ST_LAST_Q_NS] == 0
        st[0, r47.ST_PEND_B] = st[0, r47.ST_PEND_S] = 2
        module.r47_on_risk_feedback(st, 0, L.SIDE_BUY)
        module.r47_on_risk_feedback(st, 0, L.SIDE_SELL)
        module.r47_on_risk_feedback(st, 0, 2)
        assert st[0, [r47.ST_PEND_B, r47.ST_PEND_S]].tolist() == [1, 1]


def test_local_position_is_seeded_from_the_context_position_once(python_r47):
    for module in (python_r47, r47):
        st = np.zeros((1, r47.ST_WIDTH), np.int64)
        assert module.seed_local_pos(st, 0) == 0 and st[0, r47.ST_POS_SET] == 0
        st[0, r47.ST_CTX_POS] = -2
        assert module.seed_local_pos(st, 0) == -2 and st[0, r47.ST_POS_SET] == 1
        st[0, r47.ST_CTX_POS] = 5
        assert module.seed_local_pos(st, 0) == -2
