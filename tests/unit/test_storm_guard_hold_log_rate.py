"""A standing HALT hold is logged when it starts to block and then at intervals.

The supervisor evaluates StormGuard once a second. Each hold logged a warning on
every tick, so one daily-loss stop wrote about 60,000 identical lines a day and
buried the other warnings of the engine log.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk import storm_guard as storm_guard_mod
from hft_platform.risk.storm_guard import StormGuard

_HOLDS = ("reconciliation", "daily_loss", "kill_switch", "manual_latch")


def _halted(hold: str) -> StormGuard:
    guard = StormGuard()
    guard.trigger_halt("TEST")
    setattr(guard, f"_{hold}_hold", True)
    return guard


def _blocked(log) -> list[dict]:
    return [c.kwargs for c in log.warning.call_args_list if c.args[0].startswith("stormguard_deescalation_blocked_")]


@pytest.mark.parametrize("hold", _HOLDS)
def test_a_standing_hold_is_logged_once_and_still_holds(hold: str) -> None:
    guard = _halted(hold)
    with patch.object(storm_guard_mod, "logger") as log:
        for _ in range(100):
            guard.update(feed_gap_s=0.0)
    assert len(_blocked(log)) == 1
    assert guard.state == StormGuardState.HALT


def test_a_standing_hold_is_repeated_with_the_number_of_silent_ticks() -> None:
    guard = _halted("daily_loss")
    # Whole seconds: with a fraction, 300 additions of 1.0 can end just below the 300 s interval.
    clock = float(int(storm_guard_mod.time.monotonic()))
    with (
        patch.object(storm_guard_mod, "logger") as log,
        patch.object(storm_guard_mod.time, "monotonic", side_effect=lambda: clock),
    ):
        for _ in range(301):
            guard.update(feed_gap_s=0.0)
            clock += 1.0
    assert [c["ticks_not_logged"] for c in _blocked(log)] == [0, 299]


def test_another_hold_is_logged_at_once() -> None:
    guard = _halted("daily_loss")
    with patch.object(storm_guard_mod, "logger") as log:
        guard.update(feed_gap_s=0.0)
        guard._daily_loss_hold = False
        guard._manual_latch_hold = True
        guard.update(feed_gap_s=0.0)
    names = [c.args[0] for c in log.warning.call_args_list]
    assert names == [
        "stormguard_deescalation_blocked_daily_loss_hold",
        "stormguard_deescalation_blocked_manual_latch_hold",
    ]
