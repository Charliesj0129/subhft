"""Kernel parity for two Python states the kernel must see at the moment they change.

Subject: hotpath.risk.risk_decide_new over the ctl words RiskPublisher keeps in step with
  * RiskEngine's config-reload state (K_CONFIG_STATE, set by RiskEngine.set_config_state_sink when a reload
    begins, cleared only by a publish cycle that republished every limit from the reloaded config), and
  * StormGuard's halt-exemption set (K_HALT_EXEMPT, cleared by StormGuard.set_halt_exempt_sink before
    revoke_halt_exemption returns; K_EXEMPT_SYNC_FAULT when that sink fails).
Reference: RiskEngine.evaluate (RISK_CONFIG_RELOAD_FAILED / RISK_CONFIG_CHANGED) and StormGuard.validate
on the same state, from the rig test_hotpath_slowcode_parity builds.
"""

from __future__ import annotations

import copy
import threading
from collections import Counter
from types import SimpleNamespace

import pytest

from hft_platform.hotpath import control as control_mod
from hft_platform.hotpath import risk as hr
from hft_platform.hotpath.control import RiskPublisher, UnsupportedRiskConfigError
from hft_platform.risk.storm_guard import StormGuard
from tests.unit.hotpath import test_hotpath_risk_parity as base
from tests.unit.hotpath import test_hotpath_slowcode_parity as p5

pytestmark = pytest.mark.timeout(func_only=True)

Case = base.Case
SID = base.SID
OTHER = "OTHER_EXEMPT_STRATEGY"
RELOAD_FAILED = "RISK_CONFIG_RELOAD_FAILED"
CHANGED = "RISK_CONFIG_CHANGED"


def _boom(self, config):
    raise RuntimeError("reload_thresholds failed")


def _kernel(rig, case: Case) -> int:
    s = rig.hp.symbol_ids[case.sym]
    wall, mono = rig.clock.wall, rig.clock.mono
    return int(hr.risk_decide_new(rig.hp.ctl, rig.hp.rk, s, case.side, case.price, case.qty, wall, mono, 0, 0)[0])


def _word(rig, k: int) -> int:
    return int(rig.hp.ctl[k])


def _fail_reload(rig, monkeypatch) -> None:
    with monkeypatch.context() as m:
        m.setattr(StormGuard, "reload_thresholds", _boom)
        with pytest.raises(RuntimeError):
            rig.engine.on_config_reload(copy.deepcopy(rig.engine.config))
    assert rig.engine._config_reload_failed is True


def _reload_ok(rig, mutate=None) -> None:
    cfg = copy.deepcopy(rig.engine.config)
    if mutate is not None:
        mutate(cfg)
    rig.engine.on_config_reload(cfg)
    assert rig.engine._config_reload_failed is False


def _evaluate(rig, case: Case):
    return rig.engine.evaluate(rig.intent(case, rig.clock.wall))


@pytest.fixture(scope="module")
def rig(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        base.hermetic_env(mp)
        cfg = base.config_for("prod_tuned", tmp_path_factory.mktemp("sink_cfg"))
        built = p5.SlowRig("prod_tuned", cfg, mp)
        assert p5.decide(built, Case()).code == hr.R_OK
        yield built


@pytest.fixture(autouse=True)
def _consistent_rig_after_each_test(rig):
    yield
    _reload_ok(rig)
    assert p5.decide(rig, Case()).code == hr.R_OK
    assert _word(rig, hr.K_CONFIG_STATE) == 0 and _word(rig, hr.K_EXEMPT_SYNC_FAULT) == 0


@pytest.fixture
def engine(monkeypatch):
    base.hermetic_env(monkeypatch)
    return base.make_engine(base.config_for("prod", base.ROOT), StormGuard(), base._Store())


def test_new_reason_codes_follow_the_last_two_taken_and_carry_the_engine_text():
    assert (hr.R_CONFIG_RELOAD, hr.R_EXEMPT_SYNC) == (41, 42)
    assert hr.REASON_TEXT[hr.R_CONFIG_RELOAD] == RELOAD_FAILED
    assert hr.REASON_TEXT[hr.R_EXEMPT_SYNC] == "HOTPATH_HALT_EXEMPT_SYNC_FAILED"
    assert {hr.K_CONFIG_STATE, hr.K_EXEMPT_SYNC_FAULT} == {25, 26}


def test_kernel_rejects_new_the_moment_a_reload_fails_before_any_publish(rig, monkeypatch):
    case = Case()
    out = p5.decide(rig, case)
    assert out.code == hr.R_OK and out.decision.approved
    assert _word(rig, hr.K_CONFIG_STATE) == 0
    _fail_reload(rig, monkeypatch)
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    decision = _evaluate(rig, case)
    assert not decision.approved and decision.reason_code == RELOAD_FAILED


def test_kernel_rejects_exactly_where_engine_rejects_while_reload_is_failed_over_edge_table(rig, monkeypatch):
    cases = [c for c in base.edge_cases(rig) if c.delta <= p5.MAX_AGE_NS][::31]
    assert len(cases) > 50
    _fail_reload(rig, monkeypatch)
    for case in cases:
        out = p5.decide(rig, case)
        assert out.code == hr.R_CONFIG_RELOAD, f"case={case!r}"
        assert not out.decision.approved and out.decision.reason_code == RELOAD_FAILED, f"case={case!r}"
    _reload_ok(rig)
    tally: Counter = Counter()
    for case in cases:
        out = p5.decide(rig, case)
        p5.assert_exact(out)
        tally[out.code] += 1
    assert tally[hr.R_OK] > 0 and tally[hr.R_CONFIG_RELOAD] == 0


def test_kernel_keeps_rejecting_after_the_reload_finishes_until_a_publish_cycle_republishes(rig):
    case = Case()
    assert p5.decide(rig, case).code == hr.R_OK
    _reload_ok(rig)
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    out = p5.decide(rig, case)
    assert _word(rig, hr.K_CONFIG_STATE) == 0
    assert out.code == hr.R_OK and out.decision.approved


def test_kernel_decides_from_the_reloaded_limits_once_the_publisher_republished(rig):
    def one_lot(cfg):
        cfg["strategies"][SID]["max_position_lots"] = 1

    case = Case(qty=2)
    assert p5.decide(rig, case).code == hr.R_OK
    _reload_ok(rig, one_lot)
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    out = p5.decide(rig, case)
    assert out.code == hr.R_POSITION_LIMIT
    assert not out.decision.approved
    p5.assert_exact(out)


def test_kernel_rejects_the_intent_engine_rejected_as_config_changed_mid_evaluation(rig, monkeypatch):
    case = Case()
    assert p5.decide(rig, case).code == hr.R_OK
    original = rig.pb.check
    fired: list[int] = []

    def reload_during_check(intent):
        if not fired:
            fired.append(1)
            _reload_ok(rig)
        return original(intent)

    monkeypatch.setattr(rig.pb, "check", reload_during_check)
    decision = _evaluate(rig, case)
    assert not decision.approved and decision.reason_code == CHANGED
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    monkeypatch.undo()
    out = p5.decide(rig, case)
    assert out.code == hr.R_OK and out.decision.approved


def test_publish_cycle_overlapped_by_a_newer_reload_does_not_clear_the_config_word(rig, monkeypatch):
    case = Case()
    assert p5.decide(rig, case).code == hr.R_OK
    real = rig.pub.publish_constants

    def reload_mid_cycle(now_ns):
        real(now_ns)
        _reload_ok(rig)

    monkeypatch.setattr(rig.pub, "publish_constants", reload_mid_cycle)
    rig.publish(case)
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    monkeypatch.undo()
    rig.publish(case)
    assert _word(rig, hr.K_CONFIG_STATE) == 0
    assert _kernel(rig, case) == hr.R_OK


def test_publish_cycle_started_during_an_inflight_reload_does_not_clear_the_config_word(rig, monkeypatch):
    case = Case()
    assert p5.decide(rig, case).code == hr.R_OK
    engine = rig.engine
    generation = engine._begin_config_reload()
    assert generation is not None
    real = rig.pub.publish_constants

    def finish_mid_cycle(now_ns):
        real(now_ns)
        assert engine._finish_config_reload(generation) is True
        engine._config_reload_lock.release()

    monkeypatch.setattr(rig.pub, "publish_constants", finish_mid_cycle)
    rig.publish(case)
    assert engine._config_reload_failed is False
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    monkeypatch.undo()
    rig.publish(case)
    assert _word(rig, hr.K_CONFIG_STATE) == 0


def test_publish_cycle_that_raises_leaves_the_config_word_set(rig, monkeypatch):
    case = Case()
    assert p5.decide(rig, case).code == hr.R_OK
    _reload_ok(rig)

    def broken(now_ns, now_mono):
        raise RuntimeError("publish_state failed")

    monkeypatch.setattr(rig.pub, "publish_state", broken)
    errors = rig.pub.errors
    rig.pub.publish()
    assert rig.pub.errors == errors + 1
    assert _word(rig, hr.K_CONFIG_STATE) == 1
    assert _kernel(rig, case) == hr.R_CONFIG_RELOAD
    monkeypatch.undo()
    rig.publish(case)
    assert _word(rig, hr.K_CONFIG_STATE) == 0


def test_config_state_sink_receives_current_state_then_begin_and_finish_of_a_clean_reload(engine):
    seen: list[bool] = []
    engine.set_config_state_sink(seen.append)
    assert seen == [False]
    engine.on_config_reload(copy.deepcopy(engine.config))
    assert seen == [False, True, False]


def test_config_state_sink_stays_inconsistent_when_the_reload_fails(engine, monkeypatch):
    seen: list[bool] = []
    engine.set_config_state_sink(seen.append)
    with monkeypatch.context() as m:
        m.setattr(StormGuard, "reload_thresholds", _boom)
        with pytest.raises(RuntimeError):
            engine.on_config_reload(copy.deepcopy(engine.config))
    assert seen == [False, True]
    assert engine._config_reload_failed is True


def test_config_state_sink_install_reports_an_engine_whose_reload_already_failed(engine, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(StormGuard, "reload_thresholds", _boom)
        with pytest.raises(RuntimeError):
            engine.on_config_reload(copy.deepcopy(engine.config))
    seen: list[bool] = []
    engine.set_config_state_sink(seen.append)
    assert seen == [True]


def test_raising_config_state_sink_does_not_abort_the_reload_or_leak_the_reload_lock(engine):
    def broken(inconsistent: bool) -> None:
        raise OSError("sink failed")

    engine.set_config_state_sink(broken)
    engine.on_config_reload(copy.deepcopy(engine.config))
    assert engine._config_reload_failed is False
    assert engine._config_reload_lock.acquire(blocking=False)
    engine._config_reload_lock.release()


def test_publisher_refuses_an_engine_without_a_config_state_sink(engine):
    engine.set_config_state_sink = None
    with pytest.raises(UnsupportedRiskConfigError, match="config state sink"):
        RiskPublisher(base.make_hot_path(), engine, SID)


def test_publisher_refuses_a_stormguard_without_a_halt_exempt_sink(engine):
    engine.storm_guard = SimpleNamespace(broker_silence_ns=lambda: 0, set_state_sink=lambda sink: None)
    with pytest.raises(UnsupportedRiskConfigError, match="halt-exempt sink"):
        RiskPublisher(base.make_hot_path(), engine, SID)


def test_revoke_halt_exemption_runs_the_sink_after_the_set_changed_and_before_returning():
    guard = StormGuard(halt_exempt_strategies=frozenset({SID, OTHER}))
    seen: list[tuple[str, bool]] = []
    guard.set_halt_exempt_sink(lambda strategy_id: seen.append((strategy_id, guard.is_halt_exempt(strategy_id))))
    assert guard.revoke_halt_exemption(SID) is True
    assert seen == [(SID, False)]
    assert guard.is_halt_exempt(OTHER) is True


def test_revoke_halt_exemption_of_a_strategy_that_is_not_exempt_does_not_call_the_sink():
    guard = StormGuard(halt_exempt_strategies=frozenset({SID}))
    seen: list[str] = []
    guard.set_halt_exempt_sink(seen.append, seen.append)
    assert guard.revoke_halt_exemption(OTHER) is False
    assert seen == []


def test_revoke_halt_exemption_completes_and_reports_when_the_sink_raises():
    guard = StormGuard(halt_exempt_strategies=frozenset({SID}))
    failed: list[str] = []

    def broken(strategy_id: str) -> None:
        raise OSError("sink failed")

    guard.set_halt_exempt_sink(broken, failed.append)
    assert guard.revoke_halt_exemption(SID) is True
    assert guard.is_halt_exempt(SID) is False
    assert failed == [SID]


def test_revoke_halt_exemption_completes_when_the_failure_sink_raises_too():
    guard = StormGuard(halt_exempt_strategies=frozenset({SID}))

    def broken(strategy_id: str) -> None:
        raise OSError("sink failed")

    guard.set_halt_exempt_sink(broken, broken)
    assert guard.revoke_halt_exemption(SID) is True
    assert guard.is_halt_exempt(SID) is False


def test_revoked_exemption_rejects_the_very_next_decision_without_a_publish(rig):
    case = Case(sg_state=3, exempt=True)
    out = p5.decide(rig, case)
    assert out.code == hr.R_OK and out.decision.approved
    assert _word(rig, hr.K_HALT_EXEMPT) == 1
    assert rig.sg.revoke_halt_exemption(SID) is True
    assert _word(rig, hr.K_HALT_EXEMPT) == 0
    assert _kernel(rig, case) == hr.R_STORM_HALT
    decision = _evaluate(rig, case)
    assert not decision.approved and decision.reason_code == hr.REASON_TEXT[hr.R_STORM_HALT]
    rig.publish(case)
    assert _kernel(rig, case) == hr.R_STORM_HALT


def test_revoking_another_strategys_exemption_leaves_this_strategys_exemption_in_the_kernel(rig):
    case = Case(sg_state=3, exempt=True)
    assert p5.decide(rig, case).code == hr.R_OK
    rig.sg.grant_halt_exemption(OTHER)
    assert rig.sg.revoke_halt_exemption(OTHER) is True
    assert _word(rig, hr.K_HALT_EXEMPT) == 1
    assert _word(rig, hr.K_EXEMPT_SYNC_FAULT) == 0
    assert _kernel(rig, case) == hr.R_OK


class _ReadHook(frozenset):
    """A frozenset that runs hook once, on the first membership test, before answering."""

    def __new__(cls, items, hook):
        obj = super().__new__(cls, items)
        obj.hook = hook
        return obj

    def __contains__(self, item):
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()
        return super().__contains__(item)


def test_publish_cycle_that_read_the_exemption_before_a_revoke_cannot_write_it_back(rig):
    """The hook revokes on another thread while the cycle is reading the set, then waits at most 50 ms for it.

    With the mirror under StormGuard's lock the revoke blocks until the cycle finished (the wait times out,
    the 50 ms is that unavoidable bounded wait) and its sink clears the word last; without the lock the revoke
    finishes inside the wait and the cycle writes the stale 1 over it.
    """
    case = Case(sg_state=3, exempt=True)
    assert p5.decide(rig, case).code == hr.R_OK
    revoked = threading.Event()
    results: list[bool] = []

    def revoke() -> None:
        results.append(rig.sg.revoke_halt_exemption(SID))
        revoked.set()

    worker = threading.Thread(target=revoke)

    def hook() -> None:
        worker.start()
        revoked.wait(0.05)

    rig.sg._halt_exempt_strategies = _ReadHook(frozenset({SID}), hook)
    rig.pub.publish_state(rig.clock.wall, rig.clock.mono)
    worker.join(5)
    assert results == [True]
    assert _word(rig, hr.K_HALT_EXEMPT) == 0
    assert _kernel(rig, case) == hr.R_STORM_HALT


def test_failing_exemption_sink_rejects_new_until_the_next_publish_rewrites_the_exemption(rig, monkeypatch):
    case = Case(sg_state=3, exempt=True)
    assert p5.decide(rig, case).code == hr.R_OK
    real = control_mod._store_word

    def failing(ctl, k, value):
        if k == hr.K_HALT_EXEMPT:
            raise OSError("store failed")
        real(ctl, k, value)

    with monkeypatch.context() as m:
        m.setattr(control_mod, "_store_word", failing)
        assert rig.sg.revoke_halt_exemption(SID) is True
    assert rig.sg.is_halt_exempt(SID) is False
    assert _word(rig, hr.K_HALT_EXEMPT) == 1
    assert _word(rig, hr.K_EXEMPT_SYNC_FAULT) == 1
    assert _kernel(rig, case) == hr.R_EXEMPT_SYNC
    control_mod.store_sg_state(rig.hp.ctl, 0)
    assert _kernel(rig, case) == hr.R_EXEMPT_SYNC
    rig.publish(case)
    assert _word(rig, hr.K_HALT_EXEMPT) == 0
    assert _word(rig, hr.K_EXEMPT_SYNC_FAULT) == 0
    assert _kernel(rig, case) == hr.R_STORM_HALT
