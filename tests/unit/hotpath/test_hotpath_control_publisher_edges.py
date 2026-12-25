"""Risk publisher edges: a stale-day kernel halt request, the exempt-bypass export, the publish thread and the store words."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hft_platform.hotpath import control as control_mod
from hft_platform.hotpath import risk as R
from hft_platform.hotpath.control import RiskPublisher
from hft_platform.risk.engine import RiskEngine
from tests.unit.hotpath import test_hotpath_risk_parity as base
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]


@pytest.fixture
def risk_rig(tmp_path, monkeypatch):
    base.hermetic_env(monkeypatch)
    rig = base.Rig("prod_tuned", base.config_for("prod_tuned", tmp_path), monkeypatch)
    yield rig
    rig.pub.stop()


def test_a_kernel_halt_request_from_before_the_current_day_latches_a_pending_release_and_leaves_the_soft_limit(
    risk_rig, monkeypatch
):
    rig = risk_rig
    halt = Mock()
    monkeypatch.setattr(RiskEngine, "_check_daily_loss_halt", halt)
    R.p5_dl_request(rig.hp.ctl, R.DLF_HALT | R.DLF_SOFT, rig.clock.wall + 100, 1)
    assert rig.pub.apply_kernel_requests() is True
    assert rig.dl.halt_triggered is True
    assert rig.dl._halt_reason == "DAILY_LOSS_LIMIT"
    assert rig.dl._halt_release_pending is True
    assert rig.dl.soft_limit_active is False
    assert rig.dl._soft_limit_cooldown_until_ns == 0
    halt.assert_called_once()
    assert rig.pub.apply_kernel_requests() is False
    halt.assert_called_once()


def test_a_kernel_request_for_the_current_day_sets_the_soft_limit_without_a_halt(risk_rig, monkeypatch):
    rig = risk_rig
    halt = Mock()
    monkeypatch.setattr(RiskEngine, "_check_daily_loss_halt", halt)
    until = rig.clock.wall + 100
    R.p5_dl_request(rig.hp.ctl, R.DLF_SOFT, until, rig.clock.wall)
    assert rig.pub.apply_kernel_requests() is True
    assert rig.dl.halt_triggered is False
    assert rig.dl.soft_limit_active is True
    assert rig.dl._soft_limit_cooldown_until_ns == until
    halt.assert_not_called()


def test_a_publisher_takes_the_broker_silence_source_it_is_given_and_publishes_with_it(risk_rig):
    rig = risk_rig
    rig.pub.stop()
    seen: list[int] = []

    def silence() -> int:
        seen.append(1)
        return 0

    pub = RiskPublisher(rig.hp, rig.engine, base.SID, broker_silence_ns=silence)
    pub.publish()
    assert pub.errors == 0
    assert pub.broker_silence_ns is silence
    assert seen
    assert int(rig.hp.ctl[R.K_BP_START_MONO]) == 0
    pub.stop()


def test_the_stormguard_state_is_mirrored_even_when_it_has_no_state_lock(risk_rig, monkeypatch):
    rig = risk_rig
    rig.sg.trigger_halt("lockless_publish")
    with monkeypatch.context() as patch:
        patch.setattr(rig.sg, "_state_lock", None)
        rig.hp.ctl[R.K_SG_STATE] = R.SG_NORMAL
        rig.pub.publish()
    assert rig.pub.errors == 0
    assert int(rig.hp.ctl[R.K_SG_STATE]) == R.SG_HALT


def test_halt_exempt_bypasses_counted_by_the_kernel_reach_the_stormguard_metric_once(risk_rig, monkeypatch):
    rig = risk_rig
    counter = Mock()
    monkeypatch.setattr(rig.sg, "metrics", SimpleNamespace(stormguard_halt_exempt_bypass_total=counter), raising=False)
    rig.hp.ctl[R.K_P5_EXEMPT_BYPASS] = 3
    rig.pub.export_kernel_counters()
    counter.inc.assert_called_once_with(3)
    rig.pub.export_kernel_counters()
    counter.inc.assert_called_once_with(3)
    rig.hp.ctl[R.K_P5_EXEMPT_BYPASS] = 4
    rig.pub.export_kernel_counters()
    assert [call.args for call in counter.inc.call_args_list] == [(3,), (1,)]


def test_the_publish_thread_publishes_at_start_and_each_period_and_stops_for_good(risk_rig, monkeypatch):
    rig = risk_rig
    calls: list[str] = []
    enough = threading.Event()

    def publish() -> None:
        calls.append(threading.current_thread().name)
        if len(calls) >= 4:
            enough.set()

    monkeypatch.setattr(rig.pub, "publish", publish)
    rig.pub.start(period_s=0.001)
    assert calls[0] == threading.current_thread().name
    assert enough.wait(10)
    thread = rig.pub._thread
    assert thread is not None
    assert thread.name == "hotpath-risk-publisher"
    rig.pub.stop()
    assert rig.pub._thread is None
    assert not thread.is_alive()
    settled = len(calls)
    assert {name for name in calls[1:]} == {"hotpath-risk-publisher"}
    threading.Event().wait(0.02)
    assert len(calls) == settled
    rig.pub.stop()


def test_the_store_and_load_words_run_as_plain_python_and_agree_with_the_compiled_ones():
    plain = load_interpreted("control").control
    for module in (plain, control_mod):
        ctl, _ = R.new_control(1)
        module.store_sg_state(ctl, R.SG_HALT)
        assert ctl[R.K_SG_STATE] == R.SG_HALT
        module._store_word(ctl, R.K_TRADING_ENABLED, 1)
        assert module._load_word(ctl, R.K_TRADING_ENABLED) == 1
        assert module._load_word(ctl, R.K_SG_STATE) == R.SG_HALT
