"""A wall clock that steps over 05:00 must not make the compiled kernel drop today's loss.

The kernel rolls the trading day on its own clock. Python notices the step and holds HALT, but only on its next
supervise tick, about a second later; until then the kernel must refuse by itself.
"""

from __future__ import annotations

import pytest

from hft_platform.hotpath import risk as hr
from tests.unit.hotpath import test_hotpath_risk_parity as base
from tests.unit.hotpath import test_hotpath_slowcode_parity as p5

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(60, func_only=True)]

LOSS = -14_000 * 10_000
STEP_NS = base.DAY_NS


@pytest.fixture
def rig(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        base.hermetic_env(mp)
        built = p5.SlowRig("prod", base.config_for("prod", tmp_path), mp)
        built.reset_python_state(base.Case(dl=base.DLState(acc0=LOSS)))
        built.dl.watch_clock()
        built.pub.publish()
        yield built
    assert built.pub.errors == 0


def _decide(rig) -> int:
    clock, case = rig.clock, base.Case()
    s = rig.hp.symbol_ids[case.sym]
    return int(
        hr.risk_decide_new(rig.hp.ctl, rig.hp.rk, s, case.side, case.price, case.qty, clock.wall, clock.mono, 0, 0)[0]
    )


def test_an_opening_order_is_refused_after_the_clock_steps_over_the_day_roll(rig):
    assert _decide(rig) == hr.R_DL_SOFT
    rig.clock.wall += STEP_NS
    rig.pub.publish()
    assert _decide(rig) == hr.R_DL_UNCERTAIN


def test_the_block_is_closed_before_the_kernel_clock_takes_the_step(rig, monkeypatch):
    seen = []
    monkeypatch.setattr(rig.hp, "reanchor_clock", lambda: seen.append(_decide(rig)))
    rig.clock.wall += STEP_NS
    rig.pub.publish()
    assert seen == [hr.R_DL_UNCERTAIN]


def test_the_kernel_opens_again_once_the_clock_is_vouched_for(rig):
    rig.clock.wall += STEP_NS
    rig.pub.publish()
    rig.clock.wall -= STEP_NS
    rig.dl.watch_clock()
    rig.dl._accumulated_loss.clear()
    rig.pub.publish()
    assert _decide(rig) == hr.R_OK


def test_a_day_that_really_passes_still_rolls(rig):
    rig.clock.wall += STEP_NS
    rig.clock.mono += STEP_NS
    rig.pub.publish()
    assert _decide(rig) == hr.R_OK
