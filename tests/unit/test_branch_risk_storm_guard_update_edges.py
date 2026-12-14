"""StormGuard.update / update_with_lob edges: HALT stamping, additive-only toxicity, crossed book.

Every escalation site must stamp its cooldown clock (otherwise ``now - 0.0`` is
trivially past any cooldown), and a toxicity or crossed-book signal may only
raise the state, never lower it.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hft_platform.risk.drift_burst_detector import ToxicityResult
from hft_platform.risk.storm_guard import RiskThresholds, StormGuard, StormGuardState

MID_X2 = 2_000_000
SPREAD = 10_000
T0 = 1_000.0


@pytest.fixture(autouse=True)
def _clean_stormguard_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("HFT_STORMGUARD_"):
            monkeypatch.delenv(name, raising=False)


def _guard(*, detector=None, on_halt_callback=None, halt_cooldown_s=60.0, warm_cooldown_s=30.0, de_escalate_n=1):
    guard = StormGuard(thresholds=RiskThresholds(), on_halt_callback=on_halt_callback, drift_burst_detector=detector)
    guard._storm_cooldown_s = 30.0
    guard._halt_cooldown_s = halt_cooldown_s
    guard._warm_cooldown_s = warm_cooldown_s
    guard._de_escalate_threshold = de_escalate_n
    guard._warm_reescalation_cooldown_s = 0.0
    return guard


def _detector(score: float):
    return SimpleNamespace(
        evaluate=lambda *args: ToxicityResult(burst_detected=False, toxicity_score=score, burst_event=None)
    )


def _force_target(monkeypatch, holder: list):
    monkeypatch.setattr(StormGuard, "_evaluate_target_state", lambda self, *args, **kwargs: holder[0])


def test_update_stamps_halt_entry_so_halt_waits_out_its_cooldown(monkeypatch):
    target = [(StormGuardState.HALT, "forced")]
    _force_target(monkeypatch, target)
    guard = _guard()

    with patch("time.monotonic", return_value=T0):
        assert guard.update() == StormGuardState.HALT
    assert guard._halt_entry_ts == T0

    target[0] = (StormGuardState.NORMAL, "")
    with patch("time.monotonic", return_value=T0 + 10.0):
        assert guard.update() == StormGuardState.HALT
    with patch("time.monotonic", return_value=T0 + 61.0):
        assert guard.update() == StormGuardState.NORMAL


def test_update_fires_the_halt_callback_once_and_outside_the_state_lock(monkeypatch):
    _force_target(monkeypatch, [(StormGuardState.HALT, "forced")])
    seen: list[bool] = []
    guard = _guard(on_halt_callback=lambda: seen.append(guard._state_lock.locked()))

    guard.update()
    guard.update()

    assert seen == [False]


def test_update_does_not_stamp_halt_entry_for_a_storm_target(monkeypatch):
    _force_target(monkeypatch, [(StormGuardState.STORM, "forced")])
    guard = _guard()

    with patch("time.monotonic", return_value=T0):
        guard.update()

    assert guard.state == StormGuardState.STORM
    assert guard._halt_entry_ts == 0.0
    assert guard._storm_entry_ts == T0


def test_crossed_book_does_not_downgrade_a_halt_to_storm():
    guard = _guard()
    with patch("time.monotonic", return_value=T0):
        guard.trigger_halt("DAILY_LOSS_LIMIT_EXCEEDED")

    with patch("time.monotonic", return_value=T0 + 50.0):
        state = guard.update_with_lob(MID_X2, spread_scaled=-SPREAD, symbol="TMFK6")

    assert state == StormGuardState.HALT
    assert guard.state == StormGuardState.HALT
    assert guard.last_state_change == T0
    assert guard._storm_entry_ts == T0


def test_crossed_book_does_not_restart_the_storm_cooldown_when_already_in_storm():
    guard = _guard()
    with patch("time.monotonic", return_value=T0):
        guard.trigger_storm("order_queue_full")

    with patch("time.monotonic", return_value=T0 + 20.0):
        state = guard.update_with_lob(MID_X2, spread_scaled=-1, symbol="TMFK6")

    assert state == StormGuardState.STORM
    assert guard._storm_entry_ts == T0
    assert guard.last_state_change == T0


def test_crossed_book_from_normal_escalates_to_storm_and_stamps_the_cooldown():
    guard = _guard()

    with patch("time.monotonic", return_value=T0):
        state = guard.update_with_lob(MID_X2, spread_scaled=-1, symbol="TMFK6")

    assert state == StormGuardState.STORM
    assert guard._storm_entry_ts == T0


def test_toxicity_above_entry_while_warm_repins_warm_so_it_cannot_clear_early():
    guard = _guard(detector=_detector(0.7))
    with patch("time.monotonic", return_value=T0):
        guard.update(latency_us=6_000)
    assert guard.state == StormGuardState.WARM
    assert guard._warm_entry_ts == T0

    with patch("time.monotonic", return_value=T0 + 29.0):
        assert guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6") == StormGuardState.WARM
    assert guard._warm_entry_ts == T0 + 29.0

    with patch("time.monotonic", return_value=T0 + 31.0):
        assert guard.update() == StormGuardState.WARM


def test_toxicity_never_lowers_storm_and_does_not_restamp_the_warm_clock():
    guard = _guard(detector=_detector(0.9))
    with patch("time.monotonic", return_value=T0):
        guard.update(latency_us=25_000)
    assert guard.state == StormGuardState.STORM
    stamp = guard.last_state_change
    assert guard._warm_entry_ts == T0

    with patch("time.monotonic", return_value=T0 + 5.0):
        state = guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6")

    assert state == StormGuardState.STORM
    assert guard.last_state_change == stamp
    assert guard._warm_entry_ts == T0


def test_toxicity_never_lowers_halt():
    guard = _guard(detector=_detector(0.9))
    guard.trigger_halt("KILL_SWITCH_FILE")

    state = guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6")

    assert state == StormGuardState.HALT
    assert guard.state == StormGuardState.HALT


def test_toxicity_in_the_hold_band_of_a_state_that_changed_meanwhile_does_not_rearm_warm():
    guard = _guard(detector=_detector(0.45))
    with patch("time.monotonic", return_value=T0):
        guard.update(latency_us=6_000)
    assert guard.state == StormGuardState.WARM

    class _RacingLock:
        def __init__(self, inner):
            self._inner = inner
            self._armed = True

        def __enter__(self):
            self._inner.acquire()
            if self._armed:
                self._armed = False
                guard.state = StormGuardState.NORMAL
            return self

        def __exit__(self, *exc):
            self._inner.release()
            return False

        def locked(self):
            return self._inner.locked()

    guard._state_lock = _RacingLock(guard._state_lock)
    with patch("time.monotonic", return_value=T0 + 9.0):
        state = guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6")

    assert state == StormGuardState.NORMAL
    assert guard._warm_entry_ts == T0


def test_toxicity_in_the_hold_band_keeps_an_existing_warm_alive():
    guard = _guard(detector=_detector(0.45))
    with patch("time.monotonic", return_value=T0):
        guard.update(latency_us=6_000)

    with patch("time.monotonic", return_value=T0 + 25.0):
        state = guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6")

    assert state == StormGuardState.WARM
    assert guard._warm_entry_ts == T0 + 25.0


def test_update_with_lob_fires_the_halt_callback_outside_the_lock_when_a_transition_requests_it(monkeypatch):
    original = StormGuard._transition

    def transition_requesting_the_callback(self, new_state, reason):
        old_state, _ = original(self, new_state, reason)
        return old_state, True

    monkeypatch.setattr(StormGuard, "_transition", transition_requesting_the_callback)
    seen: list[bool] = []
    guard = _guard(detector=_detector(0.7), on_halt_callback=lambda: seen.append(guard._state_lock.locked()))

    state = guard.update_with_lob(MID_X2, SPREAD, 0.0, 1, "TMFK6")

    assert state == StormGuardState.WARM
    assert seen == [False]
