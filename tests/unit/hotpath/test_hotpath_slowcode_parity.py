"""P5: every former kernel slow code is an exact in-kernel decision, checked against the real RiskEngine.

Subject: hotpath.risk.risk_decide_new (and kernel.emit_intents, which calls it) over the ctl/rk
arrays RiskPublisher fills from a real RiskEngine. Reference: RiskEngine.evaluate on the same state,
with a pending provider wired so the reduce-only rule and the position limit see the same pending
buys and sells the kernel is given. One injected clock drives timebase.now_ns,
timebase.monotonic_ns and time.monotonic_ns for both sides.

Contract on every case:
  * kernel R_OK                 -> Python approves (no false approval, ever)
  * kernel reject, not fail-closed -> Python rejects with the same reason text
  * kernel fail-closed reject   -> only R_STALE_CONTROL past the heartbeat age (counted); every
                                   other Python approval is matched
  * daily-loss mutations Python makes on the intent (hard latch, soft trigger, soft recovery) are
    reproduced by RiskPublisher.apply_kernel_requests from the kernel's request
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections import Counter

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hft_platform.core import timebase
from hft_platform.core.pricing import SymbolMetadataPriceScaleProvider
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.hotpath import risk as hr
from hft_platform.hotpath.layout import CMD_KIND, CMD_REASON, OP_NEW, OP_REJECT, OP_SLOW_INTENT
from hft_platform.hotpath.r47 import G_SLOW
from hft_platform.risk.engine import RiskEngine
from tests.unit.hotpath import test_hotpath_interpreted_parity as interp_mod
from tests.unit.hotpath import test_hotpath_risk_parity as base

pytestmark = pytest.mark.timeout(func_only=True)

Case = base.Case
SID = base.SID
MAX_AGE_NS = base.MAX_AGE_NS
GENERIC_WALL = base.GENERIC_WALL
DAY_NS = base.DAY_NS
FAIL_CLOSED = {hr.R_STALE_CONTROL, hr.R_UNRESOLVED, hr.R_OVERFLOW, hr.R_DL_UNCERTAIN}
PENDING = (0, 0, 0, 1, 2, 3)
EXAMPLES = 600


class SlowRig(base.Rig):
    """base.Rig with a pending provider on the RiskEngine and the monotonic clock injected too."""

    def __init__(self, name, config_path, mp) -> None:
        self.pending = [0, 0]

        def make(cfg, sg, store):
            provider = SymbolMetadataPriceScaleProvider(SymbolMetadata(str(base.SYMBOLS_FILE)))
            engine = RiskEngine(
                str(cfg),
                asyncio.Queue(),
                asyncio.Queue(),
                price_scale_provider=provider,
                storm_guard=sg,
                position_provider=store,
                pending_provider=lambda _sym, _sid: (self.pending[0], self.pending[1]),
            )
            engine._trace_sampler = None
            return engine

        mp.setattr(base, "make_engine", make)
        super().__init__(name, config_path, mp)
        mp.setattr(timebase, "monotonic_ns", lambda: self.clock.mono)


@pytest.fixture(scope="module", params=("prod", "prod_tuned"))
def rig(request, tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        base.hermetic_env(mp)
        cfg = base.config_for(request.param, tmp_path_factory.mktemp("p5_cfg"))
        yield SlowRig(request.param, cfg, mp)


@dataclasses.dataclass
class Result:
    case: Case
    pb: int
    ps: int
    code: int
    aux0: int
    aux1: int
    decision: object
    requested: bool
    py_latch: tuple
    kernel_latch: tuple


def _latch(rig: SlowRig) -> tuple:
    dl = rig.dl
    dl.roll_daily_boundary()
    return (
        bool(dl.halt_triggered),
        dl._halt_reason,
        bool(dl.soft_limit_active),
        int(dl._soft_limit_cooldown_until_ns),
    )


def decide(rig: SlowRig, case: Case, pb: int = 0, ps: int = 0) -> Result:
    ctl, rk = rig.hp.ctl, rig.hp.rk
    rig.pending[:] = [pb, ps]
    rig.reset_python_state(case)
    rig.pub._p5_applied = int(ctl[hr.K_P5_KS_SEQ])
    rig.publish(case)
    s = rig.hp.symbol_ids[case.sym]
    wall, mono = rig.clock.wall, rig.clock.mono
    seq0 = int(ctl[hr.K_P5_KS_SEQ])
    code, aux0, aux1 = (
        int(x) for x in hr.risk_decide_new(ctl, rk, s, case.side, case.price, case.qty, wall, mono, pb, ps)
    )
    requested = int(ctl[hr.K_P5_KS_SEQ]) != seq0
    decision = rig.engine.evaluate(rig.intent(case, wall))
    py_latch = _latch(rig)
    rig.reset_python_state(case)
    if requested:
        assert rig.pub.apply_kernel_requests(), f"publisher refused the kernel's request. case={case!r}"
    kernel_latch = _latch(rig)
    return Result(case, pb, ps, code, aux0, aux1, decision, requested, py_latch, kernel_latch)


def expected_reason(code: int, sym: str, aux0: int, aux1: int) -> str:
    if code == hr.R_DL_SOFT:
        return f"SOFT_LIMIT: loss={aux0} >= threshold={aux1}"
    if code == hr.R_DL_HARD:
        return f"DAILY_LOSS_LIMIT_EXCEEDED: loss={aux0} >= limit={aux1}"
    return base.expected_reason(code, sym, aux0, aux1)


def assert_exact(out: Result) -> str:
    """The P5 contract for one case; returns 'ok', 'reject' or 'fail_closed'."""
    ctx = f"case={out.case!r} pending=({out.pb}, {out.ps}) code={out.code} aux=({out.aux0}, {out.aux1})"
    assert not (hr.SLOW_FIRST <= out.code <= hr.SLOW_LAST), f"risk_decide_new returned a slow code. {ctx}"
    if out.code not in FAIL_CLOSED:
        assert out.py_latch == out.kernel_latch, (
            f"daily-loss mutation differs: python={out.py_latch} kernel={out.kernel_latch}. {ctx}"
        )
    if out.code == hr.R_OK:
        assert out.decision.approved, f"kernel approved, Python rejected {out.decision.reason_code!r}. {ctx}"
        return "ok"
    if out.code in FAIL_CLOSED:
        if out.decision.approved:
            assert out.code == hr.R_STALE_CONTROL and out.case.delta > MAX_AGE_NS, f"false reject. {ctx}"
        return "fail_closed"
    assert not out.decision.approved, f"kernel rejected {hr.REASON_TEXT[out.code]}, Python approved. {ctx}"
    want = expected_reason(out.code, out.case.sym, out.aux0, out.aux1)
    assert out.decision.reason_code == want, f"python={out.decision.reason_code!r} kernel={want!r}. {ctx}"
    return "reject"


def test_risk_decide_new_matches_python_over_randomized_states_with_pending(rig):
    tally: Counter = Counter()
    kinds: Counter = Counter()

    @settings(max_examples=EXAMPLES, **base.FUZZ_SETTINGS)
    @given(case=base.case_strategy(rig), pb=st.sampled_from(PENDING), ps=st.sampled_from(PENDING))
    def fuzz(case, pb, ps):
        out = decide(rig, case, pb, ps)
        tally[out.code] += 1
        kinds[assert_exact(out)] += 1

    fuzz()
    assert tally[hr.R_OK] > 0 and kinds["reject"] > 0
    assert {hr.R_STORM_HALT, hr.R_PRICE_CAP, hr.R_POSITION_LIMIT} <= set(tally)
    print(f"P5FUZZ[{rig.name}] kinds={dict(kinds)} codes={dict(sorted(tally.items()))}")


def test_risk_decide_new_matches_python_on_comparator_edge_table(rig):
    tally: Counter = Counter()
    for case in base.edge_cases(rig):
        for pb, ps in ((0, 0), (1, 0), (0, 1), (2, 2)):
            out = decide(rig, case, pb, ps)
            assert_exact(out)
            tally[out.code] += 1
    wanted = {hr.R_OK, hr.R_DL_SOFT, hr.R_DL_HARD, hr.R_DL_HALT, hr.R_DL_AWAITING_MARK, hr.R_REDUCE_UNVERIFIED}
    assert wanted <= set(tally), f"edge table never reached {wanted - set(tally)}"


def test_halt_exempt_strategy_follows_the_stormguard_exemption_rule_in_kernel(rig):
    before = int(rig.hp.ctl[hr.K_P5_EXEMPT_BYPASS])
    seen: Counter = Counter()
    for sg_state in (2, 3):
        for exempt in (False, True):
            for net in range(-2, 3):
                for side in (0, 1):
                    for pb, ps in ((0, 0), (0, 1), (1, 0)):
                        for silence in (None, 2_000_000_000):
                            case = Case(sg_state=sg_state, exempt=exempt, net=net, side=side, bp_silence=silence)
                            out = decide(rig, case, pb, ps)
                            seen[(sg_state, exempt, assert_exact(out))] += 1
    assert seen[(3, True, "ok")] > 0 and seen[(2, True, "ok")] > 0
    assert seen[(3, False, "ok")] > 0, "a reducing order must pass HALT without the exemption"
    assert int(rig.hp.ctl[hr.K_P5_EXEMPT_BYPASS]) > before, "HALT_EXEMPT bypasses were not counted"


def test_unresolved_row_rejects_with_unresolved_code_instead_of_slow_path():
    ctl, rk = hr.new_control(2)
    ctl[hr.K_TRADING_ENABLED] = 1
    ctl[hr.K_PUBLISH_MAX_AGE] = MAX_AGE_NS
    ctl[hr.K_PUBLISH_MONO] = base.MONO_BASE
    assert hr.risk_decide_new(ctl, rk, 1, 0, 10_000, 1, GENERIC_WALL, base.MONO_BASE, 0, 0)[0] == hr.R_UNRESOLVED
    assert hr.REASON_TEXT[hr.R_UNRESOLVED] == "HOTPATH_RISK_ROW_UNRESOLVED"


def test_stale_control_rejects_and_counts_one_alert_per_intent(rig):
    case = Case()
    out = decide(rig, case)
    assert out.code == hr.R_OK
    ctl, rk = rig.hp.ctl, rig.hp.rk
    s = rig.hp.symbol_ids[case.sym]
    beat = int(ctl[hr.K_PUBLISH_MONO])
    count = int(ctl[hr.K_P5_STALE_REJECTS])
    for mono in (beat + MAX_AGE_NS + 1, beat - 1, beat + 10 * MAX_AGE_NS):
        code = hr.risk_decide_new(ctl, rk, s, 0, 10_000, 1, rig.clock.wall, mono, 0, 0)[0]
        assert code == hr.R_STALE_CONTROL
    assert int(ctl[hr.K_P5_STALE_REJECTS]) == count + 3
    assert rig.pub.kernel_counters()["stale_control_rejects"] == count + 3


def test_overflow_rejects_where_python_rejects_too(rig):
    for case, pb, ps in (
        (Case(net=1, side=0), -1, 0),
        (Case(net=-1, side=1), 0, -1),
    ):
        out = decide(rig, case, pb, ps)
        assert out.code == hr.R_OVERFLOW
        assert not out.decision.approved, out.decision.reason_code
    ctl, rk = hr.new_control(1)
    ctl[hr.K_TRADING_ENABLED] = 1
    ctl[hr.K_PUBLISH_MAX_AGE] = MAX_AGE_NS
    ctl[hr.K_MAX_LOTS] = 10
    rk[0, hr.RK_VALID] = 1
    rk[0, hr.RK_PRICE_CAP] = hr.INT64_MAX
    rk[0, hr.RK_MULT] = 10
    rk[0, hr.RK_MAX_NOTIONAL] = rk[0, hr.RK_PER_SYM_NOTIONAL] = hr.INT64_MAX
    code = hr.risk_decide_new(ctl, rk, 0, 0, hr.INT64_MAX // 10, 2, GENERIC_WALL, 0, 0, 0)[0]
    assert code == hr.R_OVERFLOW
    assert int(ctl[hr.K_P5_OVERFLOW_REJECTS]) == 1


def test_reduce_only_bypass_counts_pending_same_side_orders(rig):
    assert decide(rig, Case()).code == hr.R_OK
    lots = int(rig.hp.ctl[hr.K_MAX_LOTS])
    case = Case(net=lots + 2, side=1)
    approved = decide(rig, case, 0, 0)
    assert approved.code == hr.R_OK and approved.decision.approved
    consumed = decide(rig, case, 0, 2 * lots + 2)
    assert_exact(consumed)
    assert consumed.code == hr.R_POSITION_LIMIT, "pending sells already cover the position: the order no longer reduces"
    halted = decide(rig, Case(sg_state=3, net=1, side=1), 0, 1)
    assert halted.code == hr.R_REDUCE_UNVERIFIED
    assert halted.decision.reason_code == "STORMGUARD_REDUCE_UNVERIFIED"


def test_daily_loss_boundary_crossing_is_decided_from_the_next_day_total(rig):
    bound = base.boundary_of(GENERIC_WALL) + DAY_NS
    hard = rig.thr.hard
    codes = {}
    for unreal in (0, -(hard - 1), -hard, 5 * hard):
        for wall in (bound - 1, bound, bound + 1):
            dl = base.DLState(acc0=-2 * hard, unreal=unreal, boundary_kind=0 if wall < bound else 1)
            out = decide(rig, Case(wall=wall, dl=dl))
            assert_exact(out)
            codes[(unreal, wall)] = out.code
    assert codes[(0, bound - 1)] == hr.R_DL_HARD
    assert codes[(0, bound)] == hr.R_OK, "a new day starts from the clamped unrealized total, not yesterday's loss"
    assert codes[(-hard, bound + 1)] == hr.R_DL_HARD
    assert codes[(5 * hard, bound)] == hr.R_OK


def test_kernel_daily_loss_requests_reproduce_python_mutations(rig):
    thr = rig.thr
    mutated = Counter()
    for total in (-thr.hard, -thr.soft, -(thr.recovery - 1), 0):
        for soft_active in (False, True):
            for off in (-1, 1):
                for net in (-1, 0, 1):
                    dl = base.dl_with_total(total, soft_active=soft_active, cooldown_off=off)
                    out = decide(rig, Case(net=net, side=0, dl=dl))
                    assert_exact(out)
                    if out.requested:
                        mutated[out.code] += 1
    assert mutated[hr.R_DL_HARD] > 0 and mutated[hr.R_DL_SOFT] > 0 and mutated[hr.R_OK] > 0


def test_shadow_state_holds_until_the_publisher_acknowledges(rig):
    hard = rig.thr.hard
    case = Case(dl=base.dl_with_total(-hard))
    out = decide(rig, case)
    assert out.code == hr.R_DL_HARD and out.requested
    ctl, rk = rig.hp.ctl, rig.hp.rk
    s = rig.hp.symbol_ids[case.sym]
    rig.reset_python_state(Case(dl=base.dl_with_total(0)))
    rig.dl.halt_triggered = False
    seq = int(ctl[hr.K_P5_KS_SEQ])
    rig.pub._p5_applied = seq - 1
    rig.pub.publish_daily_loss_block(rig.clock.wall)
    ctl[hr.K_SG_STATE] = 0
    code = hr.risk_decide_new(ctl, rk, s, 0, 10_000, 1, rig.clock.wall, rig.clock.mono, 0, 0)[0]
    assert code == hr.R_DL_HALT, "an unacknowledged kernel latch must keep rejecting"
    assert rig.pub.apply_kernel_requests()
    assert rig.dl.halt_triggered is True
    rig.pub.publish_daily_loss_block(rig.clock.wall)
    assert int(ctl[hr.K_P5_DL_ACK]) == seq


def test_torn_or_failed_daily_loss_block_rejects_uncertain(rig):
    case = Case()
    assert decide(rig, case).code == hr.R_OK
    ctl, rk = rig.hp.ctl, rig.hp.rk
    s = rig.hp.symbol_ids[case.sym]
    args = (ctl, rk, s, 0, 10_000, 1, rig.clock.wall, rig.clock.mono, 0, 0)
    ver = int(ctl[hr.K_P5_DL_VER])
    ctl[hr.K_P5_DL_VER] = ver | 1
    try:
        assert hr.risk_decide_new(*args)[0] == hr.R_DL_UNCERTAIN
    finally:
        ctl[hr.K_P5_DL_VER] = ver
    hr.p5_dl_fail_closed(ctl)
    assert hr.risk_decide_new(*args)[0] == hr.R_DL_UNCERTAIN
    assert int(ctl[hr.K_P5_DL_VER]) & 1 == 0


def test_emit_intents_never_emits_slow_intent_over_randomized_states(rig):
    g = rig.r47["g"]
    kinds: Counter = Counter()

    @settings(max_examples=EXAMPLES // 2, **base.FUZZ_SETTINGS)
    @given(case=base.case_strategy(rig, qtys=(1,)))
    def fuzz(case):
        slow0 = int(g[G_SLOW])
        rig.reset_python_state(case)
        rig.pub._p5_applied = int(rig.hp.ctl[hr.K_P5_KS_SEQ])
        rig.publish(case)
        s = rig.hp.symbol_ids[case.sym]
        wall, mono = rig.clock.wall, rig.clock.mono
        want = int(hr.risk_decide_new(rig.hp.ctl.copy(), rig.hp.rk, s, case.side, case.price, 1, wall, mono, 0, 0)[0])
        row = rig.emit(s, case, wall, mono)
        kind = int(row[CMD_KIND])
        assert kind != OP_SLOW_INTENT
        assert int(g[G_SLOW]) == slow0
        if want == hr.R_OK:
            assert kind == OP_NEW or int(row[CMD_REASON]) == hr.R_HALT_POST_APPROVE
        else:
            assert (kind, int(row[CMD_REASON])) == (OP_REJECT, want)
        kinds[kind] += 1

    fuzz()
    assert kinds[OP_NEW] > 0 and kinds[OP_REJECT] > 0 and kinds[OP_SLOW_INTENT] == 0


@pytest.fixture(scope="module")
def interpreted():
    return interp_mod._load_interpreted()


def test_interpreted_risk_decide_new_matches_compiled(rig, interpreted):
    @settings(max_examples=EXAMPLES // 2, **base.FUZZ_SETTINGS)
    @given(case=base.case_strategy(rig), pb=st.sampled_from(PENDING), ps=st.sampled_from(PENDING))
    def fuzz(case, pb, ps):
        rig.reset_python_state(case)
        rig.pub._p5_applied = int(rig.hp.ctl[hr.K_P5_KS_SEQ])
        rig.publish(case)
        s = rig.hp.symbol_ids[case.sym]
        a = (rig.hp.ctl.copy(), rig.hp.rk.copy())
        b = (rig.hp.ctl.copy(), rig.hp.rk.copy())
        tail = (s, case.side, case.price, case.qty, rig.clock.wall, rig.clock.mono, pb, ps)
        left = tuple(int(x) for x in hr.risk_decide_new(*a, *tail))
        right = tuple(int(x) for x in interpreted.risk.risk_decide_new(*b, *tail))
        assert left == right, f"case={case!r}"
        np.testing.assert_array_equal(a[0], b[0])

    fuzz()
