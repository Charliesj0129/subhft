"""Daily-loss stop: what a day roll, a restore and a stale mark do to the figure it judges."""

from __future__ import annotations

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.validators import DailyLossLimitValidator

DAY_NS = 86_400 * 1_000_000_000
NOW_NS = 1_800_000_000_000_000_000


@pytest.fixture
def clock(monkeypatch):
    now = {"ns": NOW_NS}
    monkeypatch.setattr(timebase, "now_ns", lambda: now["ns"])
    return now


def _validator(soft: int = 2_000, hard: int = 5_000) -> DailyLossLimitValidator:
    limits = {"soft_limit_ntd": soft, "hard_limit_ntd": hard, "soft_recovery_ntd": 1, "price_scale": 1}
    return DailyLossLimitValidator({"intraday_pnl": limits})


def _check(validator: DailyLossLimitValidator) -> tuple[bool, str]:
    return validator.check(OrderIntent(1, "S", "AAA", IntentType.NEW, Side.BUY, 100, 1))


def test_a_manual_reset_equals_a_new_validator(clock) -> None:
    used = _validator()
    for slot in (
        "_unrealized_pnl",
        "_soft_limit_cooldown_until_ns",
        "_last_consistent_total_pnl",
        "_last_consistent_ts_ns",
        "_last_consistent_mono_ns",
        "_unrealized_day_open",
    ):
        setattr(used, slot, -7)
    for slot in (
        "halt_triggered",
        "_halt_release_pending",
        "soft_limit_active",
        "_unrealized_stale",
        "_day_open_known",
        "_unrealized_complete",
        "_mark_pending",
    ):
        setattr(used, slot, True)
    used._accumulated_loss["S"] = -7
    used._halt_reason = "DAILY_LOSS_LIMIT"
    used._force_reset()
    fresh = _validator()
    runtime = [name for name in DailyLossLimitValidator.__slots__ if hasattr(fresh, name)]
    assert {name: getattr(used, name) for name in runtime} == {name: getattr(fresh, name) for name in runtime}


def test_the_smallest_stale_gain_does_not_survive_the_day_roll(clock) -> None:
    validator = _validator()
    validator.update_unrealized(1)
    clock["ns"] += DAY_NS
    validator.roll_daily_boundary()
    assert validator.daily_unrealized() == 0


def test_after_a_restore_the_unrealized_half_is_zero_until_the_first_mark(clock) -> None:
    first = _validator()
    first.update_unrealized(-4_000, complete=True)
    restored = _validator()
    assert restored.restore_state(first.export_state())
    assert restored.daily_unrealized() == 0
    assert _check(restored) == (False, "DAILY_LOSS_AWAITING_MARK")
    restored.update_unrealized(-4_000, complete=True)
    assert _check(restored) == (True, "OK")


def test_between_a_fill_and_the_next_mark_the_last_marked_total_is_judged(clock) -> None:
    validator = _validator()
    validator.update_unrealized(-3_000)
    validator.record_pnl("S", 3_000)
    assert _check(validator)[1].startswith("SOFT_LIMIT: loss=3000")


def test_a_mark_ends_the_stale_window(clock) -> None:
    validator = _validator(soft=4_000)
    validator.update_unrealized(-8_000, complete=True)
    validator.record_pnl("S", 1)
    validator.update_unrealized(0, complete=True)
    validator.record_pnl("S", -10_000)
    assert _check(validator) == (True, "OK")


def test_judging_the_book_alone_rolls_the_day_first(clock) -> None:
    validator = _validator()
    validator.record_pnl("S", -6_000)
    clock["ns"] += DAY_NS
    validator._evaluate_halt_from_unrealized()
    assert validator.halt_triggered is False


def test_a_flat_day_does_not_trip_a_zero_limit(clock) -> None:
    validator = _validator(hard=0)
    validator.update_unrealized(0, complete=True)
    assert validator.halt_triggered is False
    validator.update_unrealized(-1, complete=True)
    assert validator.halt_triggered is True


@pytest.mark.parametrize(("loss", "allowed"), [(9, True), (10, False)])
def test_a_strategy_without_fills_has_realized_nothing(clock, loss, allowed) -> None:
    validator = DailyLossLimitValidator({"global_defaults": {"max_daily_loss": 10}})
    validator.update_unrealized(-loss)
    assert _check(validator)[0] is allowed
