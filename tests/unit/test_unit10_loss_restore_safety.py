"""Daily loss restoration must reject malformed state without changing a latch."""

import pytest

from hft_platform.risk.validators import DailyLossLimitValidator


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("boundary_ns", True),
        ("soft_limit_cooldown_until_ns", "1"),
        ("unrealized_day_open", None),
        ("halt_triggered", 1),
        ("halt_release_pending", "false"),
        ("soft_limit_active", None),
        ("day_open_known", 0),
        ("accumulated", {"s": True}),
        ("accumulated", {1: 5}),
        ("halt_reason", "unknown"),
    ],
)
def test_restore_rejects_malformed_fields_without_changing_state(key: str, value: object) -> None:
    validator = DailyLossLimitValidator({})
    validator.halt_triggered = True
    validator._halt_reason = "DAILY_LOSS_LIMIT"
    before = validator.export_state()
    invalid = dict(before)
    invalid[key] = value

    with pytest.raises(ValueError):
        validator.restore_state(invalid)
    assert validator.export_state() == before


def test_restore_old_boundary_preserves_current_latch() -> None:
    validator = DailyLossLimitValidator({})
    validator.halt_triggered = True
    validator._halt_reason = "DAILY_LOSS_LIMIT"
    before = validator.export_state()
    old = dict(before, boundary_ns=before["boundary_ns"] - 1, halt_triggered=False, halt_reason="")

    assert validator.restore_state(old) is False
    assert validator.export_state() == before


def test_restore_obsolete_peak_latch_does_not_leave_unreleasable_halt() -> None:
    validator = DailyLossLimitValidator({})
    old = dict(validator.export_state(), halt_triggered=True, halt_reason="PEAK_DRAWDOWN", halt_release_pending=True)

    assert validator.restore_state(old) is True
    assert validator.halt_triggered is False
    assert validator.halt_reason == ""
    assert validator.export_state()["halt_release_pending"] is False
