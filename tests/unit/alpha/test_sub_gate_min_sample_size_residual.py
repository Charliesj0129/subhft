"""Residual coverage for the min_sample_size sub-gate: the out-of-sample axis and unreachable day counts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.alpha._sub_gates.min_sample_size import MinSampleSizeGate, _required_days
from hft_platform.alpha.outcomes import Outcome

_OOS_FLOORS = {"min_oos_trades": 30, "min_oos_days": 10}


@pytest.mark.parametrize(
    ("n_fills", "n_days", "min_fills", "min_days", "expected"),
    [
        (5, 0, 10, 3, None),
        (5, -2, 10, 3, None),
        (0, 4, 10, 3, None),
        (-1, 3, 0, 0, None),
        (5, 4, 10, 3, 8),
        (20, 4, 10, 3, 5),
        (20, 9, 10, 3, 10),
    ],
)
def test_required_days_is_none_without_activity_else_the_days_that_clear_both_floors(
    n_fills: int, n_days: int, min_fills: int, min_days: int, expected: int | None
) -> None:
    assert _required_days(n_fills, n_days, min_fills, min_days) == expected


def test_oos_axis_passes_on_oos_counts_and_ignores_full_sample_counts() -> None:
    result = SimpleNamespace(n_oos_trades=40, n_oos_days=12, n_fills=0, n_trading_days=0)
    out = MinSampleSizeGate().evaluate(result, config=None, thresholds=dict(_OOS_FLOORS))
    assert out.passed is True
    assert out.outcome is Outcome.PASS
    assert out.metrics["axis"] == "oos"
    assert out.metrics["n_fills"] == 40.0
    assert out.metrics["n_days"] == 12.0
    assert out.metrics["sample_adequacy_label"] == "adequate"
    assert "required_n" not in out.metrics


def test_oos_axis_short_sample_is_insufficient_with_the_days_the_fill_rate_needs() -> None:
    result = SimpleNamespace(n_oos_trades=10, n_oos_days=4)
    out = MinSampleSizeGate().evaluate(result, config=None, thresholds=dict(_OOS_FLOORS))
    assert out.passed is False
    assert out.outcome is Outcome.INSUFFICIENT_SAMPLE
    assert out.metrics["axis"] == "oos"
    assert out.metrics["required_n"] == 12
    assert out.metrics["required_n_unit"] == "trading_days"
    assert out.metrics["reachable"] is None
    assert out.metrics["sample_adequacy_label"] == "needs_more_sample"


@pytest.mark.parametrize("missing", ["n_oos_trades", "n_oos_days"])
def test_oos_axis_without_oos_counts_is_an_error_not_a_measured_failure(missing: str) -> None:
    fields = {"n_oos_trades": 40, "n_oos_days": 12}
    del fields[missing]
    out = MinSampleSizeGate().evaluate(SimpleNamespace(**fields), config=None, thresholds=dict(_OOS_FLOORS))
    assert out.passed is False
    assert out.outcome is Outcome.ERROR
    assert out.metrics == {"axis": "oos", "min_fills": 30.0, "min_days": 10.0}


def test_no_trading_days_with_only_a_fill_floor_has_no_required_day_count() -> None:
    result = SimpleNamespace(n_fills=0, n_trading_days=0)
    out = MinSampleSizeGate().evaluate(result, config=None, thresholds={"min_fills": 5})
    assert out.outcome is Outcome.INSUFFICIENT_SAMPLE
    assert out.metrics["required_n"] is None
    assert out.metrics["reachable"] is None
    assert out.metrics["sample_adequacy_label"] == "inconclusive"
