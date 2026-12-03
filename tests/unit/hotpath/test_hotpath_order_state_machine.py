"""Phantom-order check: the real R47 strategy and the kernel under arbitrary feedback.

A hypothesis RuleBasedStateMachine drives R47MakerStrategy (through
StrategyRunner) and HotPathEngine in lockstep. Rules cover book updates, ticks,
SUBMITTED, fills, CANCELLED/FAILED terminals (remaining 0 or 1), duplicate
terminals, RiskFeedback (phantom was_approved, side None, BUY/SELL, TTL expiry
followed by a terminal with the same client_order_id), GapEvent, FeatureEngine
mark_gap / mark_gap_all / reset_symbol (FBK_FEATURE_FLAGS) and clock steps
(including the exact cooldown edge).

Two kinds of oracle run after every step. The lockstep oracle: compared state and
the NEW/cancel decisions are identical. The independent oracle: pending, position
and cooldown stamp follow the documented rules of R47 (a phantom or side-less
feedback releases nothing, a terminal after a TTL release pays nothing, pending
never goes negative, a NEW is only sent when pre-step pos + pending is under
max_pos) so a bug shared by both sides would still be caught.
"""

from __future__ import annotations

import collections
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from hft_platform.contracts.execution import OrderStatus
from hft_platform.contracts.strategy import Side
from hft_platform.hotpath.layout import QUALITY_GAP, QUALITY_STATE_RESET
from tests.unit.hotpath._r47_lockstep import (
    MS,
    LockstepRig,
    ManualClock,
    SimOrder,
    StepOutcome,
    clear_engine_env,
    install_clock,
    make_bidask,
    make_tick,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(30, func_only=True)]

STALE_LAG_NS = 600 * MS
TTL_REASON = "live_order_ttl_expired"
CORRUPT_BITS = QUALITY_GAP | QUALITY_STATE_RESET


def _book(mid: int, half: int, nb: int, na: int, qty_b: list[int], qty_a: list[int], ts_ns: int) -> Any:
    """half=-1 builds a crossed book, half=0 a locked one, otherwise spread = 2*half+1 points."""
    ask0 = mid + half + (1 if half >= 0 else 0)
    bids = [(mid - half - k, qty_b[k]) for k in range(nb)]
    asks = [(ask0 + k, qty_a[k]) for k in range(na)]
    return make_bidask(ts_ns, bids, asks)


class R47OrderLockstep(RuleBasedStateMachine):
    CLOCK = ManualClock()
    coverage: collections.Counter[str] = collections.Counter()

    def __init__(self) -> None:
        super().__init__()
        self.rig: LockstepRig | None = None
        self.mid = 23000
        self.max_pos = 1
        self.cooldown_ns = 0

    def teardown(self) -> None:
        if self.rig is not None:
            self.rig.close()
            self.rig = None

    # ---- bookkeeping -----------------------------------------------------

    @property
    def live(self) -> LockstepRig:
        assert self.rig is not None
        return self.rig

    def _open_orders(self) -> list[SimOrder]:
        return [o for o in self.live.orders.values() if not o.done]

    def _terminated(self) -> list[SimOrder]:
        return [o for o in self.live.orders.values() if o.terminal_count > 0]

    def _both(self) -> tuple[dict[str, Any], dict[str, Any]]:
        return self.live.pstate(), self.live.kstate()

    def _assert_pending(self, pre: dict[str, Any], dec_buy: int, dec_sell: int, what: str) -> None:
        """Both implementations release exactly dec_* slots (floored at zero) and nothing else."""
        want_b = max(0, pre["pend_b"] - dec_buy)
        want_s = max(0, pre["pend_s"] - dec_sell)
        for impl, post in zip(("python", "kernel"), self._both(), strict=True):
            assert (post["pend_b"], post["pend_s"]) == (want_b, want_s), (what, impl, pre, post)

    # ---- invariants -------------------------------------------------------

    @invariant()
    def kernel_state_equals_python_and_pending_is_never_negative(self) -> None:
        if self.rig is None:
            return
        assert self.rig.state_diff() == {}
        for post in self._both():
            assert post["pend_b"] >= 0
            assert post["pend_s"] >= 0

    # ---- setup -----------------------------------------------------------------

    @initialize(cooldown_ms=st.sampled_from([0, 1000]), max_pos=st.sampled_from([1, 2]))
    def build_rig(self, cooldown_ms: int, max_pos: int) -> None:
        self.CLOCK.reset()
        self.rig = LockstepRig(self.CLOCK, cooldown_ms=cooldown_ms, max_pos=max_pos)
        self.max_pos = max_pos
        self.cooldown_ns = cooldown_ms * MS

    # ---- market data --------------------------------------------------------

    def _market(self, payload: Any, lag_ns: int, pre: dict[str, Any]) -> StepOutcome:
        out = self.live.market(payload, delivery_lag_ns=lag_ns)
        assert out.py_dropped == out.kernel_rejected
        assert out.py_new == out.k_new, (out.py_new, out.k_new)
        assert out.py_cancel_sides == out.k_cancel_sides, (out.py_cancel_sides, out.k_cancel_sides)
        pos, max_pos = pre["pos"], self.max_pos
        for side, _price in out.py_new:
            # Pre-step state: a NEW buy needs pos + pending below the cap, a sell the mirror.
            if side == 0:
                assert pos + pre["pend_b"] < max_pos and pos < max_pos, ("buy over cap", pre)
            else:
                assert pos - pre["pend_s"] > -max_pos and pos > -max_pos, ("sell over cap", pre)
        assert [s for s, _ in out.py_new].count(0) <= 1
        assert [s for s, _ in out.py_new].count(1) <= 1
        post = self.live.pstate()
        if pre["fe_q"] & CORRUPT_BITS and post["fe_q"] == 0:
            # A feature update that carried GAP or STATE_RESET is skipped by R47: PE and the QI widening
            # must be exactly what they were before the update, in both implementations.
            for impl, state in zip(("python", "kernel"), self._both(), strict=True):
                assert (state["pe_h"], state["pe_warm"], state["qiw"]) == (pre["pe_h"], pre["pe_warm"], pre["qiw"]), (
                    "flagged feature update was not skipped",
                    impl,
                    pre,
                    state,
                )
            self.coverage["flagged_update_skipped"] += 1
        self.coverage["new"] += len(out.py_new)
        self.coverage["cancel_sides"] += len(out.py_cancel_sides)
        return out

    @rule(
        step=st.integers(-4, 4),
        half=st.sampled_from([-1, 0, 1, 2, 2, 3, 3, 4]),
        nb=st.sampled_from([0, 1, 3, 5]),
        na=st.sampled_from([0, 1, 4, 5]),
        qty_b=st.lists(st.integers(0, 25), min_size=5, max_size=5),
        qty_a=st.lists(st.integers(0, 25), min_size=5, max_size=5),
        ts_lag=st.sampled_from([0, 0, 0, 50 * MS]),
        delivery_lag=st.sampled_from([0, 0, 0, 0, STALE_LAG_NS]),
    )
    def book_update(self, step, half, nb, na, qty_b, qty_a, ts_lag, delivery_lag) -> None:
        self.mid += step
        pre = self.live.pstate()
        payload = _book(self.mid, half, nb, na, qty_b, qty_a, self.CLOCK.wall - ts_lag)
        out = self._market(payload, delivery_lag, pre)
        for order in out.new_orders:
            self.coverage["order"] += 1
            assert order.price > 0

    @rule(delta=st.sampled_from([-1, 0, 1]), step=st.sampled_from([-2, -1, 1, 2]))
    def book_update_at_cooldown_edge(self, delta: int, step: int) -> None:
        """Land exactly cooldown-1ns, cooldown, cooldown+1ns after the last quote (strict less-than)."""
        last_q = self.live.pstate()["last_q"]
        if last_q <= 0 or self.cooldown_ns <= 0:
            return
        target = last_q + self.cooldown_ns + delta
        if target > self.CLOCK.wall:
            self.live.advance(target - self.CLOCK.wall)
        self.mid += step
        pre = self.live.pstate()
        payload = _book(self.mid, 3, 5, 5, [3] * 5, [2] * 5, self.CLOCK.wall)
        out = self._market(payload, 0, pre)
        self.coverage["edge_update"] += 1
        if delta >= 0:
            assert self.CLOCK.wall - last_q >= self.cooldown_ns

    @rule(offset=st.integers(-6, 6), volume=st.sampled_from([0, 1, 2, 5]), ts_lag=st.sampled_from([0, 0, 50 * MS]))
    def tick(self, offset: int, volume: int, ts_lag: int) -> None:
        pre = self.live.pstate()
        out = self._market(make_tick(self.CLOCK.wall - ts_lag, self.mid + offset, volume), 0, pre)
        assert out.py_new == [] and out.py_cancel_sides == []

    @rule(ms=st.sampled_from([1, 10, 100, 999, 1000, 1001, 2500]))
    def advance_clock(self, ms: int) -> None:
        self.live.advance(ms * MS)

    # ---- broker feedback ----------------------------------------------------------

    @precondition(lambda self: self.rig is not None and any(not o.submitted for o in self.rig.orders.values()))
    @rule(data=st.data())
    def submitted(self, data: Any) -> None:
        order = data.draw(st.sampled_from([o for o in self.live.orders.values() if not o.submitted]))
        pre, _ = self._both()
        self.live.submitted(order)
        self._assert_pending(pre, 0, 0, "submitted")
        self.coverage["submitted"] += 1

    @precondition(lambda self: self.rig is not None and any(not o.done for o in self.rig.orders.values()))
    @rule(data=st.data())
    def fill(self, data: Any) -> None:
        order = data.draw(st.sampled_from(self._open_orders()))
        pre, _ = self._both()
        self.live.fill(order)
        sign = 1 if order.side == Side.BUY else -1
        is_buy = order.side == Side.BUY
        self._assert_pending(pre, 1 if is_buy else 0, 0 if is_buy else 1, "fill")
        for post in self._both():
            assert post["pos"] == pre["pos"] + sign
            if post["pend_b"] == 0 and post["pend_s"] == 0:
                assert post["last_q"] == 0
            else:
                assert post["last_q"] == pre["last_q"]
        self.coverage["fill"] += 1

    @precondition(lambda self: self.rig is not None and any(not o.done for o in self.rig.orders.values()))
    @rule(
        data=st.data(),
        status=st.sampled_from([OrderStatus.CANCELLED, OrderStatus.FAILED]),
        remaining=st.sampled_from([0, 1]),
    )
    def terminal(self, data: Any, status: OrderStatus, remaining: int) -> None:
        order = data.draw(st.sampled_from(self._open_orders()))
        self._terminal(order, status, remaining)

    @precondition(lambda self: self.rig is not None and any(o.terminal_count > 0 for o in self.rig.orders.values()))
    @rule(data=st.data(), status=st.sampled_from([OrderStatus.CANCELLED, OrderStatus.FAILED]))
    def duplicate_terminal(self, data: Any, status: OrderStatus) -> None:
        order = data.draw(st.sampled_from(self._terminated()))
        self._terminal(order, status, 1)
        self.coverage["duplicate_terminal"] += 1

    def _terminal(self, order: SimOrder, status: OrderStatus, remaining: int) -> None:
        pre, _ = self._both()
        skip = self.live.terminal(order, status, remaining)
        pays = 0 if skip else remaining
        is_buy = order.side == Side.BUY
        self._assert_pending(pre, pays if is_buy else 0, 0 if is_buy else pays, "terminal")
        if skip:
            assert order.coid not in self.live.strat._ttl_released_keys
            self.coverage["terminal_after_ttl_skipped"] += 1
        self.coverage["terminal"] += 1

    def _feedback(self, side: Side | None, reason: str, was_approved: bool, intent_id: int) -> None:
        pre, _ = self._both()
        self.live.risk_feedback(side=side, reason=reason, was_approved=was_approved, intent_id=intent_id)
        releases = (not was_approved) and side is not None
        dec_b = 1 if releases and side == Side.BUY else 0
        dec_s = 1 if releases and side == Side.SELL else 0
        self._assert_pending(pre, dec_b, dec_s, f"risk_feedback approved={was_approved} side={side}")
        for post in self._both():
            assert (post["pos"], post["last_q"], post["last_bid"], post["last_ask"]) == (
                pre["pos"],
                pre["last_q"],
                pre["last_bid"],
                pre["last_ask"],
            )

    @rule(
        side=st.sampled_from([Side.BUY, Side.SELL, None]),
        reason=st.sampled_from([TTL_REASON, "dlq_expired", "RISK_REJECT"]),
        intent_id=st.integers(1, 50),
    )
    def phantom_feedback(self, side: Side | None, reason: str, intent_id: int) -> None:
        """was_approved=True: the order reached the broker, so nothing may be released."""
        self._feedback(side, reason, True, intent_id)
        self.coverage["phantom"] += 1

    @rule(side=st.sampled_from([Side.BUY, Side.SELL, None]), intent_id=st.integers(1, 50))
    def risk_rejection(self, side: Side | None, intent_id: int) -> None:
        self._feedback(side, "RISK_REJECT", False, intent_id)
        self.coverage["rejection_no_side" if side is None else "rejection"] += 1

    @precondition(lambda self: self.rig is not None and bool(self.rig.orders))
    @rule(data=st.data())
    def ttl_expiry(self, data: Any) -> None:
        order = data.draw(st.sampled_from(list(self.live.orders.values())))
        self._feedback(order.side, TTL_REASON, False, order.intent_id)
        assert order.coid in self.live.strat._ttl_released_keys
        self.coverage["ttl_expiry"] += 1

    @rule(how=st.sampled_from(["gap", "gap_all", "reset"]))
    def feature_flags(self, how: str) -> None:
        """FeatureEngine.mark_gap / mark_gap_all / reset_symbol against the kernel's FBK_FEATURE_FLAGS."""
        pre, _ = self._both()
        self.live.feature_flags(how)
        self._assert_pending(pre, 0, 0, f"feature_flags {how}")
        untracked_gap_all = how == "gap_all" and not pre["fe_known"]
        bit = QUALITY_STATE_RESET if how == "reset" else QUALITY_GAP
        for impl, post in zip(("python", "kernel"), self._both(), strict=True):
            assert (post["pos"], post["last_q"], post["last_bid"], post["last_ask"]) == (
                pre["pos"],
                pre["last_q"],
                pre["last_bid"],
                pre["last_ask"],
            ), impl
            # mark_gap_all only touches symbols that already have feature state.
            assert post["fe_q"] == (pre["fe_q"] if untracked_gap_all else pre["fe_q"] | bit), (how, impl, pre, post)
            assert post["fe_known"] == (pre["fe_known"] and how != "reset"), (how, impl, pre, post)
        self.coverage[f"feature_{how}"] += 1
        if how == "reset" and pre["fe_known"]:
            self.coverage["reset_of_known_symbol"] += 1
        if untracked_gap_all:
            self.coverage["gap_all_untracked"] += 1

    @rule()
    def gap(self) -> None:
        pre, _ = self._both()
        self.live.gap()
        self._assert_pending(pre, 0, 0, "gap")
        for post in self._both():
            assert post["last_bid"] is None and post["last_ask"] is None
            assert post["last_q"] == pre["last_q"]
            assert post["pos"] == pre["pos"]
        self.coverage["gap"] += 1


@pytest.fixture()
def lockstep(monkeypatch: pytest.MonkeyPatch):
    clear_engine_env(monkeypatch)
    clock = ManualClock()
    install_clock(monkeypatch, clock)
    rig = LockstepRig(clock, cooldown_ms=0)
    yield rig
    rig.close()


def _quote_both_sides(rig: LockstepRig, mid: int = 23000) -> tuple[SimOrder, SimOrder]:
    """One wide book: the strategy sends one NEW buy and one NEW sell."""
    rig.advance(10 * MS)
    out = rig.market(_book(mid, 3, 5, 5, [3] * 5, [2] * 5, rig.clock.wall))
    assert out.py_new == out.k_new
    assert [side for side, _ in out.py_new] == [0, 1]
    buy, sell = out.new_orders
    assert (rig.pstate()["pend_b"], rig.pstate()["pend_s"]) == (1, 1)
    assert (rig.kstate()["pend_b"], rig.kstate()["pend_s"]) == (1, 1)
    return buy, sell


def test_phantom_feedback_releases_no_pending_in_either_implementation(lockstep: LockstepRig) -> None:
    rig = lockstep
    buy, sell = _quote_both_sides(rig)
    rig.submitted(buy)
    rig.submitted(sell)
    for side in (Side.BUY, Side.SELL):
        rig.risk_feedback(side=side, reason=TTL_REASON, was_approved=True, intent_id=buy.intent_id)
        assert rig.pstate()["pend_b"] == rig.kstate()["pend_b"] == 1
        assert rig.pstate()["pend_s"] == rig.kstate()["pend_s"] == 1
    # A phantom TTL feedback must not even register the release key, or the terminal that follows
    # would skip its decrement for a slot that was never released.
    assert buy.coid not in rig.strat._ttl_released_keys
    rig.risk_feedback(side=None, reason="RISK_REJECT", was_approved=False, intent_id=buy.intent_id)
    assert rig.state_diff() == {}
    assert (rig.pstate()["pend_b"], rig.pstate()["pend_s"]) == (1, 1)
    # A real rejection of the buy frees the buy slot only.
    rig.risk_feedback(side=Side.BUY, reason="RISK_REJECT", was_approved=False, intent_id=buy.intent_id)
    assert (rig.pstate()["pend_b"], rig.pstate()["pend_s"]) == (0, 1)
    assert (rig.kstate()["pend_b"], rig.kstate()["pend_s"]) == (0, 1)


def test_terminal_after_ttl_release_pays_nothing_and_a_second_terminal_pays_again(lockstep: LockstepRig) -> None:
    rig = lockstep
    buy, _sell = _quote_both_sides(rig)
    rig.submitted(buy)
    rig.risk_feedback(side=Side.BUY, reason=TTL_REASON, was_approved=False, intent_id=buy.intent_id)
    assert (rig.pstate()["pend_b"], rig.kstate()["pend_b"]) == (0, 0)
    assert buy.coid in rig.strat._ttl_released_keys
    # Second buy quote after the price moved: pending is 1 again, owned by the new order.
    rig.advance(10 * MS)
    out = rig.market(_book(23010, 3, 5, 5, [3] * 5, [2] * 5, rig.clock.wall))
    assert out.py_new == out.k_new
    assert 0 in [side for side, _ in out.py_new]
    assert (rig.pstate()["pend_b"], rig.kstate()["pend_b"]) == (1, 1)
    # The late CANCELLED of the TTL-released order must not free the new order's slot.
    skipped = rig.terminal(buy, OrderStatus.CANCELLED, 1)
    assert skipped is True
    assert (rig.pstate()["pend_b"], rig.kstate()["pend_b"]) == (1, 1)
    assert buy.coid not in rig.strat._ttl_released_keys
    # The key is spent: a duplicate terminal frees the slot (documented R47 behaviour), identically.
    skipped_again = rig.terminal(buy, OrderStatus.CANCELLED, 1)
    assert skipped_again is False
    assert (rig.pstate()["pend_b"], rig.kstate()["pend_b"]) == (0, 0)
    assert rig.state_diff() == {}


def _qi_book(rig: LockstepRig, bid_qty: int, ask_qty: int) -> StepOutcome:
    """Wide book with one-sided L1 pressure; the strategy reads it as QI skew and widens the pressured side."""
    rig.advance(10 * MS)
    return rig.market(_book(23000, 3, 5, 5, [bid_qty] * 5, [ask_qty] * 5, rig.clock.wall))


def test_feature_gap_flag_hides_exactly_one_feature_update_from_r47_in_both_implementations(
    lockstep: LockstepRig,
) -> None:
    rig = lockstep
    _qi_book(rig, 25, 1)
    pressure = rig.pstate()["qiw"]
    assert pressure != (0, 0), "buy pressure must widen a side, or this test proves nothing"
    assert rig.kstate()["qiw"] == pressure
    rig.feature_flags("gap")
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == QUALITY_GAP
    _qi_book(rig, 1, 25)
    assert rig.pstate()["qiw"] == rig.kstate()["qiw"] == pressure, "the flagged update must not move QI widening"
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == 0, "a flag is consumed by exactly one update"
    _qi_book(rig, 1, 25)
    assert rig.pstate()["qiw"] == rig.kstate()["qiw"]
    assert rig.pstate()["qiw"] != pressure, "the next unflagged update must be seen again"
    assert rig.state_diff() == {}


def test_feature_reset_forgets_symbol_state_and_flags_the_next_update_in_both_implementations(
    lockstep: LockstepRig,
) -> None:
    rig = lockstep
    _qi_book(rig, 25, 1)
    pressure = rig.pstate()["qiw"]
    assert rig.pstate()["fe_known"] and rig.kstate()["fe_known"]
    rig.feature_flags("reset")
    assert not rig.pstate()["fe_known"] and not rig.kstate()["fe_known"]
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == QUALITY_STATE_RESET
    _qi_book(rig, 1, 25)
    assert rig.pstate()["qiw"] == rig.kstate()["qiw"] == pressure
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == 0
    assert rig.pstate()["fe_known"] and rig.kstate()["fe_known"]
    assert rig.state_diff() == {}


def test_mark_gap_all_flags_only_symbols_that_already_have_feature_state(lockstep: LockstepRig) -> None:
    rig = lockstep
    rig.feature_flags("gap_all")
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == 0, "no feature state yet: nothing to flag"
    _qi_book(rig, 3, 2)
    rig.feature_flags("gap_all")
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == QUALITY_GAP
    assert rig.state_diff() == {}


def test_pending_feature_flag_survives_an_empty_book_while_the_symbol_has_no_feature_state(
    lockstep: LockstepRig,
) -> None:
    rig = lockstep
    _qi_book(rig, 25, 1)
    pressure = rig.pstate()["qiw"]
    rig.feature_flags("reset")
    rig.advance(10 * MS)
    out = rig.market(make_bidask(rig.clock.wall, [], []))
    assert out.py_new == out.k_new == []
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == QUALITY_STATE_RESET, "an empty book must not eat the flag"
    assert not rig.pstate()["fe_known"] and not rig.kstate()["fe_known"]
    _qi_book(rig, 1, 25)
    assert rig.pstate()["qiw"] == rig.kstate()["qiw"] == pressure
    assert rig.pstate()["fe_q"] == rig.kstate()["fe_q"] == 0
    assert rig.state_diff() == {}


def test_order_state_machine_stays_in_lockstep_with_kernel_under_random_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_engine_env(monkeypatch)
    install_clock(monkeypatch, R47OrderLockstep.CLOCK)
    R47OrderLockstep.coverage.clear()
    run_state_machine_as_test(
        R47OrderLockstep,
        settings=settings(
            max_examples=25,
            stateful_step_count=40,
            deadline=None,
            derandomize=True,
            database=None,
            # No shrink phase: a divergence must fail fast with its own assertion; shrinking replays
            # hundreds of examples and would hit the 30 s per-test timeout first.
            phases=(Phase.explicit, Phase.generate),
            suppress_health_check=list(HealthCheck),
        ),
    )
    cov = R47OrderLockstep.coverage
    # A green run only counts if the interesting transitions actually happened.
    for key in (
        "new",
        "order",
        "submitted",
        "fill",
        "terminal",
        "phantom",
        "ttl_expiry",
        "gap",
        "duplicate_terminal",
        "feature_gap",
        "feature_gap_all",
        "feature_reset",
        "reset_of_known_symbol",
        "flagged_update_skipped",
    ):
        assert cov[key] > 0, (key, dict(cov))
