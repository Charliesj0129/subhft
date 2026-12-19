"""Residual coverage for the maker sub-gates: a zero calibration baseline skips the fill-rate check."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.alpha._sub_gates.maker import FillRateValidationGate
from hft_platform.alpha.outcomes import Outcome


@pytest.mark.parametrize("expected", [0.0, -1.5])
def test_non_positive_baseline_fill_rate_skips_with_a_pass(expected: float) -> None:
    out = FillRateValidationGate().evaluate(
        SimpleNamespace(fill_rate_per_day=4.0),
        config=None,
        thresholds={"fill_rate_deviation_max": 0.1},
        profile=SimpleNamespace(expected_fill_rate_per_day=expected),
    )
    assert out.passed is True
    assert out.outcome is Outcome.PASS
    assert out.metrics == {}
    assert out.details == "baseline fill rate is zero — skipped"


@pytest.mark.parametrize(
    ("actual", "passed"),
    [(11.0, True), (14.9, True), (15.0, False), (4.0, False)],
)
def test_positive_baseline_fill_rate_is_judged_on_relative_deviation(actual: float, passed: bool) -> None:
    out = FillRateValidationGate().evaluate(
        SimpleNamespace(fill_rate_per_day=actual),
        config=None,
        thresholds={"fill_rate_deviation_max": 0.5},
        profile=SimpleNamespace(expected_fill_rate_per_day=10.0),
    )
    assert out.passed is passed
    assert out.metrics["deviation"] == pytest.approx(abs(actual - 10.0) / 10.0)
    assert out.metrics["expected_fill_rate"] == 10.0
