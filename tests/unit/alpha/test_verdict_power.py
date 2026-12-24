"""Verdict rules v2: when a blocking FAIL is powered enough to kill.

Covers the evidence tests in ``alpha/_sub_gates/power.py`` (``assess_fail``,
``serial_inflation``, ``mean_standard_error``), the powered-FAIL rule in
``alpha/outcomes.py`` (``_classify`` through ``derive_verdict``) and, end to
end, ``_gate_c._invoke_sub_gates_with_verdict`` on the synthetic worlds of the
judge benchmark (spec ``judge_oc_v1``, strict profile), with and without Gate
C's own maker checks (``gate_c.sharpe_is`` and siblings). Bounds for means,
ratios and Sharpe use the Student-t quantile; proportions use Wilson with the
normal quantile.

All data is a fixed-seed numpy draw or an explicit array. Draws that must hit a
given sample mean and sample std are rescaled to them exactly (``_standardized``),
so a test states the sample it asserts about. Daily PnL is in research points
(floats), not scaled ints: nothing here is hot path or broker-facing.
"""

from __future__ import annotations

import copy
import json
import math
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from scipy.stats import t as student_t

import research.registry.capability_judge_oc as oc
from hft_platform.alpha._gate_c import _invoke_sub_gates_with_verdict, _maker_core_checks
from hft_platform.alpha._sub_gates import power
from hft_platform.alpha._validation_profile import load_profile
from hft_platform.alpha.outcomes import Outcome, Verdict, VerdictResult, check_entry, derive_verdict
from hft_platform.alpha.stats import sample_skew_kurtosis
from research.registry import capability_worlds as cw

REPO_ROOT = Path(__file__).resolve().parents[3]
SPEC_PATH = REPO_ROOT / "config/research/capability/judge_oc_v1.yaml"
_ANNUALIZE = math.sqrt(252.0)

# ---------------------------------------------------------------------------
# data builders
# ---------------------------------------------------------------------------


def _standardized(seed: int, n: int) -> np.ndarray:
    """Fixed-seed normal draw rescaled to sample mean 0 and sample std (ddof=1) 1."""
    z = np.random.default_rng(seed).normal(size=n)
    return (z - z.mean()) / z.std(ddof=1)


def _daily(seed: int, n: int, mean: float, sd: float) -> np.ndarray:
    """``n`` daily values with sample mean exactly ``mean`` and sample std exactly ``sd``."""
    return mean + sd * _standardized(seed, n)


def _sample_sharpe(daily: np.ndarray) -> float:
    return float(daily.mean() / daily.std(ddof=1) * _ANNUALIZE)


def _result(daily_pnl: Any) -> SimpleNamespace:
    return SimpleNamespace(daily_pnl=daily_pnl)


def _dates(n: int) -> list[str]:
    start = date(2025, 1, 1)
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def _rows(pnl: Any, *, trips: Any = 0, fills: Any = 0) -> list[dict[str, Any]]:
    """One dated daily row per value; ``trips``/``fills`` are a constant or one value per day."""
    pnl = list(pnl)
    trips = [trips] * len(pnl) if isinstance(trips, int) else list(trips)
    fills = [fills] * len(pnl) if isinstance(fills, int) else list(fills)
    return [
        {"date": d, "pnl_pts": float(p), "trips": t, "fills": f}
        for d, p, t, f in zip(_dates(len(pnl)), pnl, trips, fills, strict=True)
    ]


def _bartlett_total(values: np.ndarray, lags: int) -> float:
    """The unclamped Bartlett-weighted variance inflation, written out independently."""
    centered = values - values.mean()
    gamma0 = float(centered @ centered)
    total = 1.0
    for lag in range(1, lags + 1):
        weight = 1.0 - lag / (lags + 1.0)
        total += 2.0 * weight * float(centered[lag:] @ centered[:-lag]) / gamma0
    return total


def _blocky(seed: int = 7, blocks: int = 20, width: int = 10) -> np.ndarray:
    """Strongly positively autocorrelated series: ``blocks`` constant runs of ``width`` days."""
    return np.repeat(np.random.default_rng(seed).normal(size=blocks), width)


# ---------------------------------------------------------------------------
# 1-2. serial_inflation / mean_standard_error
# ---------------------------------------------------------------------------


def test_serial_inflation_is_exactly_one_for_alternating_series_negative_correlation_not_credited():
    values = np.tile([1.0, -1.0], 50)
    assert _bartlett_total(values, 5) < 1.0  # the unclamped sum would narrow the interval
    assert power.serial_inflation(values, 5) == 1.0


def test_serial_inflation_exceeds_one_and_half_for_blocks_of_equal_values():
    assert power.serial_inflation(_blocky(), 5) > 1.5


def test_serial_inflation_grows_with_the_lags_allowed_for_positively_correlated_series():
    values = _blocky()
    assert power.serial_inflation(values, 1) > 1.0
    assert power.serial_inflation(values, 5) > power.serial_inflation(values, 1)


def test_serial_inflation_is_one_for_constant_series_without_variance():
    assert power.serial_inflation(np.full(40, 3.5), 5) == 1.0


def test_serial_inflation_is_one_for_fewer_than_three_values():
    assert power.serial_inflation(np.array([1.0, 5.0]), 5) == 1.0


def test_mean_standard_error_equals_sample_std_over_root_n_when_inflation_is_one():
    values = np.tile([1.0, -1.0], 50)
    assert power.serial_inflation(values, 5) == 1.0
    expected = float(values.std(ddof=1)) / math.sqrt(values.size)
    assert power.mean_standard_error(values, 5) == pytest.approx(expected, rel=1e-12)


def test_mean_standard_error_is_wider_than_iid_for_blocky_series_by_root_inflation():
    values = _blocky()
    iid = float(values.std(ddof=1)) / math.sqrt(values.size)
    inflation = power.serial_inflation(values, 5)
    assert power.mean_standard_error(values, 5) > iid
    assert power.mean_standard_error(values, 5) == pytest.approx(iid * math.sqrt(inflation), rel=1e-12)


# ---------------------------------------------------------------------------
# 3. classification of gate names
# ---------------------------------------------------------------------------


def test_assess_fail_returns_none_for_unknown_gate_name():
    assert power.assess_fail("not_a_gate", _result([1.0, 2.0, 3.0]), {}, {"threshold": 1.0}) is None


@pytest.mark.parametrize(
    "name",
    ["min_sample_size", "ic_evaluation", "fill_rate_validation_typo", "gate_c.has_fills", "gate_c.walk_forward", ""],
)
def test_assess_fail_returns_none_for_checks_without_an_evidence_test(name):
    assert power.assess_fail(name, _result([1.0, 2.0, 3.0]), {}, {}) is None


@pytest.mark.parametrize("name", sorted(power.ROBUSTNESS_GATES))
def test_assess_fail_robustness_gate_is_never_powered(name):
    # Even with a series that would be powerfully negative for an estimate gate.
    evidence = power.assess_fail(name, _result(list(_daily(1, 250, -5.0, 1.0))), {}, {"threshold": 1.0})
    assert evidence == {"powered": False, "kind": "robustness"}


def test_robustness_and_estimate_gate_names_are_disjoint_and_pinned():
    assert power.ROBUSTNESS_GATES.isdisjoint(power.ESTIMATE_GATES)
    assert power.ESTIMATE_GATES == {
        "sharpe_threshold",
        "deflated_sharpe_maker",
        "winning_day_pct",
        "edge_per_round_trip",
        "day_bootstrap_ci",
        "stationary_block_bootstrap",
        "cost_uncertainty",
        "fill_quality",
        "gate_c.sharpe_is",
        "gate_c.winning_day_pct",
        "gate_c.pnl_per_fill",
    }
    assert power.ROBUSTNESS_GATES == {
        "max_drawdown",
        "single_day_dominance",
        "loo_day_sensitivity",
        "outlier_trade_removal",
        "trade_concentration",
        "monthly_distribution",
        "inventory_mtm",
        "force_flat_residual",
        "fill_rate_validation",
        "replay_parity",
        "gate_c.max_drawdown",
    }


# ---------------------------------------------------------------------------
# 4. sharpe_threshold
# ---------------------------------------------------------------------------


def test_sharpe_threshold_is_powered_for_clearly_negative_series_over_250_days():
    daily = np.random.default_rng(11).normal(-1.0, 1.0, 250)
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    assert evidence["powered"] is True
    assert evidence["kind"] == "estimate"
    assert evidence["confidence"] == power.KILL_CONFIDENCE
    assert evidence["threshold"] == 1.0
    assert evidence["upper_bound"] < 1.0


def test_sharpe_threshold_is_not_powered_for_60_days_just_under_the_bar():
    daily = _daily(12, 60, 0.9 / _ANNUALIZE, 1.0)
    sample = _sample_sharpe(daily)
    assert 0.8 < sample < 1.0  # the gate would FAIL this: the point estimate is below 1.0
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > 1.0
    assert evidence["upper_bound"] > sample  # the bound sits on the candidate's side of the estimate


def test_sharpe_threshold_upper_bound_is_wider_for_blocky_than_iid_series():
    iid = _daily(13, 200, 0.0, 1.0)
    blocky = np.repeat(_daily(13, 20, 0.0, 1.0), 10)  # same mean and std, strong serial correlation
    assert iid.std(ddof=1) == pytest.approx(blocky.std(ddof=1), rel=0.05)
    iid_ev = power.assess_fail("sharpe_threshold", _result(list(iid)), {}, {"threshold": 1.0})
    blocky_ev = power.assess_fail("sharpe_threshold", _result(list(blocky)), {}, {"threshold": 1.0})
    assert blocky_ev["standard_error"] > iid_ev["standard_error"]


def test_sharpe_threshold_without_threshold_metric_is_not_powered_and_says_why():
    daily = list(np.random.default_rng(11).normal(-1.0, 1.0, 250))
    evidence = power.assess_fail("sharpe_threshold", _result(daily), {}, {"sharpe": -15.0})
    assert evidence["powered"] is False
    assert isinstance(evidence["no_evidence"], str) and "threshold" in evidence["no_evidence"]
    assert "upper_bound" not in evidence


def test_sharpe_threshold_with_missing_metrics_is_not_powered():
    daily = list(np.random.default_rng(11).normal(-1.0, 1.0, 250))
    evidence = power.assess_fail("sharpe_threshold", _result(daily), {}, None)
    assert evidence["powered"] is False
    assert isinstance(evidence["no_evidence"], str)


def test_sharpe_threshold_with_non_finite_threshold_is_not_powered():
    daily = list(np.random.default_rng(11).normal(-1.0, 1.0, 250))
    evidence = power.assess_fail("sharpe_threshold", _result(daily), {}, {"threshold": float("nan")})
    assert evidence["powered"] is False
    assert isinstance(evidence["no_evidence"], str)


@pytest.mark.parametrize("daily", [[], [-3.0], [-3.0, -2.0]])
def test_sharpe_threshold_with_fewer_than_three_days_is_not_powered_and_says_why(daily):
    evidence = power.assess_fail("sharpe_threshold", _result(daily), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert isinstance(evidence["no_evidence"], str) and "3" in evidence["no_evidence"]


def test_sharpe_threshold_with_missing_daily_pnl_is_not_powered():
    evidence = power.assess_fail("sharpe_threshold", _result(None), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert isinstance(evidence["no_evidence"], str)


def test_sharpe_threshold_with_constant_daily_pnl_is_not_powered_no_variance():
    evidence = power.assess_fail("sharpe_threshold", _result([-1.0] * 30), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert "variance" in evidence["no_evidence"]


def test_sharpe_threshold_with_non_finite_daily_value_is_not_powered():
    daily = list(_daily(14, 100, -1.0, 1.0))
    daily[10] = float("nan")
    evidence = power.assess_fail("sharpe_threshold", _result(daily), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert "finite" in evidence["no_evidence"]


def test_sharpe_threshold_reads_block_size_from_thresholds_when_present():
    daily = list(np.repeat(_daily(15, 25, -0.2, 1.0), 10))
    base = power.assess_fail("sharpe_threshold", _result(daily), {}, {"threshold": 1.0})
    wide = power.assess_fail(
        "sharpe_threshold", _result(daily), {"block_bootstrap_block_size_days": 10}, {"threshold": 1.0}
    )
    assert wide["standard_error"] > base["standard_error"]


@pytest.mark.parametrize("n", [8, 60, 250])
def test_sharpe_threshold_upper_bound_uses_student_t_quantile_with_n_minus_one_degrees_of_freedom(n):
    daily = _daily(16, n, 0.9 / _ANNUALIZE, 1.0)
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    quantile = float(student_t.ppf(power.KILL_CONFIDENCE, n - 1))
    assert quantile > power._Z
    point, se = _sample_sharpe(daily), evidence["standard_error"]
    assert evidence["upper_bound"] == pytest.approx(point + quantile * se, rel=1e-9)
    assert evidence["upper_bound"] > point + power._Z * se  # the normal quantile would be too narrow


def test_student_t_quantile_is_wider_than_normal_for_few_days_and_shrinks_toward_it():
    assert power._t(5) == pytest.approx(float(student_t.ppf(power.KILL_CONFIDENCE, 4)))
    assert power._t(5) > power._t(60) > power._t(250) > power._Z


def _negative_skew_series(seed: int, n: int, daily_sharpe: float) -> np.ndarray:
    """Left-skewed daily PnL (a mirrored exponential) with sample std 1 and the given daily Sharpe."""
    raw = -np.random.default_rng(seed).exponential(1.0, n)
    return (raw - raw.mean()) / raw.std(ddof=1) + daily_sharpe


def test_sharpe_threshold_negative_skew_and_negative_sharpe_bound_is_finite_and_above_the_estimate():
    daily = _negative_skew_series(91, 60, -0.05)
    skew, _ = sample_skew_kurtosis(daily)
    point = _sample_sharpe(daily)
    assert skew < -1.0 and point < 0.0
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    assert math.isfinite(evidence["upper_bound"]) and evidence["standard_error"] > 0.0
    assert evidence["upper_bound"] > point


def test_sharpe_threshold_negative_skew_strongly_negative_250_day_series_is_powered():
    daily = _negative_skew_series(92, 250, -0.5)
    skew, _ = sample_skew_kurtosis(daily)
    assert skew < -1.0 and _sample_sharpe(daily) < -5.0
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    assert evidence["upper_bound"] > _sample_sharpe(daily) and math.isfinite(evidence["upper_bound"])
    assert evidence["powered"] is True


def test_sharpe_threshold_negative_skew_weakly_negative_60_day_series_is_not_powered():
    daily = _negative_skew_series(93, 60, -0.05)
    assert _sample_sharpe(daily) < 0.0  # below the 1.0 floor: the gate would FAIL it
    evidence = power.assess_fail("sharpe_threshold", _result(list(daily)), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > 1.0


# ---------------------------------------------------------------------------
# 5. deflated_sharpe_maker
# ---------------------------------------------------------------------------


def test_deflated_sharpe_maker_threshold_is_deflated_min_alone_without_the_penalty():
    daily = list(_daily(21, 100, 0.9 / _ANNUALIZE, 1.0))
    evidence = power.assess_fail("deflated_sharpe_maker", _result(daily), {}, {"deflated_min": 0.5, "penalty": 1.25})
    assert evidence["threshold"] == 0.5


@pytest.mark.parametrize(
    ("label", "daily"),
    [
        ("unpowered", _daily(21, 100, 0.9 / _ANNUALIZE, 1.0)),  # upper bound sits above the floor
        ("powered", _daily(22, 250, -1.0, 1.0)),  # upper bound sits far below the floor
    ],
)
def test_deflated_sharpe_maker_penalty_does_not_change_powered_or_threshold(label, daily):
    # The selection penalty shrinks with more days, so only the fixed floor is a target a FAIL can be proven under.
    by_penalty = [
        power.assess_fail("deflated_sharpe_maker", _result(list(daily)), {}, {"deflated_min": 0.5, "penalty": penalty})
        for penalty in (0.0, 1.25, 6.0, 60.0)
    ]
    assert all(evidence == by_penalty[0] for evidence in by_penalty)
    assert by_penalty[0]["threshold"] == 0.5
    assert by_penalty[0]["powered"] is (label == "powered")


def test_deflated_sharpe_maker_without_a_penalty_metric_is_still_assessed():
    daily = list(_daily(22, 250, -1.0, 1.0))
    evidence = power.assess_fail("deflated_sharpe_maker", _result(daily), {}, {"deflated_min": 0.5})
    assert evidence["powered"] is True
    assert "no_evidence" not in evidence
    assert evidence["threshold"] == 0.5


def test_deflated_sharpe_maker_without_deflated_min_is_not_powered_and_says_why():
    daily = list(_daily(22, 250, -1.0, 1.0))
    evidence = power.assess_fail("deflated_sharpe_maker", _result(daily), {}, {"penalty": 1.0})
    assert evidence["powered"] is False
    assert "deflated_min" in evidence["no_evidence"]


def test_deflated_sharpe_maker_large_penalty_does_not_power_a_60_day_series_above_the_floor():
    # Sharpe -2.5 over 60 days: the bound lands between the floor (0.5) and floor + penalty (6.5).
    # Judged against floor + penalty it would be powered; against the floor alone it is not.
    daily = list(_daily(23, 60, -2.5 / _ANNUALIZE, 1.0))
    evidence = power.assess_fail("deflated_sharpe_maker", _result(daily), {}, {"deflated_min": 0.5, "penalty": 6.0})
    assert 0.5 < evidence["upper_bound"] < 6.5
    assert evidence["powered"] is False


# ---------------------------------------------------------------------------
# 6. winning_day_pct
# ---------------------------------------------------------------------------


def _win_share_days(n: int, win_pct: int, seed: int) -> np.ndarray:
    """``n`` days, ``win_pct`` percent of them winning (+1), the rest losing (-1), in shuffled order."""
    wins = n * win_pct // 100
    return np.random.default_rng(seed).permutation(np.array([1.0] * wins + [-1.0] * (n - wins)))


def test_winning_day_pct_is_powered_for_40_percent_winners_over_250_days():
    daily = _win_share_days(250, 40, seed=31)
    assert (daily > 0).mean() == 0.4
    evidence = power.assess_fail("winning_day_pct", _result(list(daily)), {}, {"threshold": 60.0})
    assert evidence["powered"] is True
    assert 40.0 < evidence["upper_bound"] < 60.0  # percent, above the sample share
    assert evidence["effective_days"] <= 250.0  # serial correlation never adds days


def test_winning_day_pct_is_not_powered_for_55_percent_winners_over_60_days():
    daily = _win_share_days(60, 55, seed=32)
    assert (daily > 0).sum() == 33
    evidence = power.assess_fail("winning_day_pct", _result(list(daily)), {}, {"threshold": 60.0})
    assert evidence["powered"] is False
    assert 55.0 < evidence["upper_bound"] <= 100.0
    assert evidence["upper_bound"] > 60.0


def test_winning_day_pct_upper_bound_is_a_percentage_between_zero_and_one_hundred():
    evidence = power.assess_fail(
        "winning_day_pct", _result(list(_win_share_days(250, 40, 31))), {}, {"threshold": 60.0}
    )
    assert 0.0 < evidence["upper_bound"] < 100.0
    assert evidence["threshold"] == 60.0


def test_winning_day_pct_counts_a_zero_pnl_day_as_not_winning():
    daily = np.array([0.0, 1.0] * 125)  # half the days win, half are exactly flat
    evidence = power.assess_fail("winning_day_pct", _result(list(daily)), {}, {"threshold": 60.0})
    assert evidence["powered"] is True
    assert evidence["upper_bound"] < 60.0


def test_winning_day_pct_wins_in_blocks_shrink_the_effective_days():
    blocky = np.repeat(np.tile([1.0, -1.0], 10), 10)  # 20 runs of 10 days, half winning
    evidence = power.assess_fail("winning_day_pct", _result(list(blocky)), {}, {"threshold": 60.0})
    assert evidence["effective_days"] < blocky.size / 1.5


def test_winning_day_pct_upper_bound_is_a_wilson_bound_with_the_normal_quantile():
    # Proportions keep the normal quantile; only means, ratios and Sharpe moved to Student t.
    daily = _win_share_days(250, 40, seed=31)
    evidence = power.assess_fail("winning_day_pct", _result(list(daily)), {}, {"threshold": 60.0})
    z = NormalDist().inv_cdf(power.KILL_CONFIDENCE)
    n, p = evidence["effective_days"], 0.4
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    assert evidence["upper_bound"] == pytest.approx((centre + half) * 100.0, rel=1e-9)


# ---------------------------------------------------------------------------
# 7. edge_per_round_trip
# ---------------------------------------------------------------------------


def test_edge_per_round_trip_is_powered_for_zero_mean_edge_with_small_spread_over_120_days():
    rows = _rows(_daily(41, 120, 0.0, 2.0), trips=5)
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    assert evidence["powered"] is True
    assert evidence["estimate"] == pytest.approx(0.0, abs=1e-9)
    assert evidence["upper_bound"] < 10.0
    assert evidence["threshold"] == 10.0


def test_edge_per_round_trip_is_not_powered_for_eight_point_edge_with_very_large_spread():
    # 8 pts/trip * 5 trips = 40 pts a day, day std 400: the bound clears the 10-pt floor.
    rows = _rows(_daily(42, 120, 40.0, 400.0), trips=5)
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    assert evidence["estimate"] == pytest.approx(8.0)
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > 10.0


def test_edge_per_round_trip_upper_bound_is_estimate_plus_student_t_times_standard_error():
    rows = _rows(_daily(44, 40, 40.0, 100.0), trips=5)
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    quantile = float(student_t.ppf(power.KILL_CONFIDENCE, 40 - 1))
    expected = evidence["estimate"] + quantile * evidence["standard_error"]
    assert evidence["upper_bound"] == pytest.approx(expected, rel=1e-9)
    assert evidence["upper_bound"] > evidence["estimate"] + power._Z * evidence["standard_error"]


def test_edge_per_round_trip_rows_without_date_are_not_powered_and_say_why():
    rows = [{k: v for k, v in row.items() if k != "date"} for row in _rows(_daily(41, 120, 0.0, 2.0), trips=5)]
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    assert evidence["powered"] is False
    assert "date" in evidence["no_evidence"]


def test_edge_per_round_trip_plain_float_rows_are_not_powered_no_dates():
    evidence = power.assess_fail(
        "edge_per_round_trip", _result(list(_daily(41, 120, 0.0, 2.0))), {}, {"threshold_pts": 10.0}
    )
    assert evidence["powered"] is False
    assert "date" in evidence["no_evidence"]


def test_edge_per_round_trip_two_rows_on_one_date_are_summed_into_one_day():
    base = _rows(_daily(43, 118, 0.0, 2.0), trips=5)
    split = [
        {"date": "2024-12-01", "pnl_pts": 10.0, "trips": 2, "fills": 0},
        {"date": "2024-12-01", "pnl_pts": 30.0, "trips": 3, "fills": 0},
    ]
    evidence = power.assess_fail("edge_per_round_trip", _result([*base, *split]), {}, {"threshold_pts": 10.0})
    total_pnl = sum(r["pnl_pts"] for r in base) + 40.0
    total_trips = 5 * 118 + 5
    # A later row for a date must add to it, not replace it: the estimate keeps both halves.
    assert evidence["estimate"] == pytest.approx(total_pnl / total_trips, rel=1e-9)
    # The same data with the split rows already merged gives the same standard error.
    merged = power.assess_fail(
        "edge_per_round_trip",
        _result([*base, {"date": "2024-12-01", "pnl_pts": 40.0, "trips": 5, "fills": 0}]),
        {},
        {"threshold_pts": 10.0},
    )
    assert evidence["standard_error"] == pytest.approx(merged["standard_error"], rel=1e-12)
    assert evidence["upper_bound"] == pytest.approx(merged["upper_bound"], rel=1e-12)


def test_edge_per_round_trip_rows_sharing_dates_count_as_days_not_rows():
    # Three rows but two distinct dates: fewer than the three days an estimate needs.
    rows = [
        {"date": "2025-01-02", "pnl_pts": 1.0, "trips": 1, "fills": 2},
        {"date": "2025-01-02", "pnl_pts": 2.0, "trips": 1, "fills": 2},
        {"date": "2025-01-03", "pnl_pts": 3.0, "trips": 1, "fills": 2},
    ]
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    assert evidence["powered"] is False
    assert "got 2" in evidence["no_evidence"]


def test_edge_per_round_trip_without_trips_is_not_powered_no_denominator():
    rows = _rows(_daily(41, 120, -3.0, 2.0), trips=0)
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {"threshold_pts": 10.0})
    assert evidence["powered"] is False
    assert "denominator" in evidence["no_evidence"]


def test_edge_per_round_trip_missing_threshold_pts_is_not_powered():
    rows = _rows(_daily(41, 120, 0.0, 2.0), trips=5)
    evidence = power.assess_fail("edge_per_round_trip", _result(rows), {}, {})
    assert evidence["powered"] is False
    assert "threshold_pts" in evidence["no_evidence"]


# ---------------------------------------------------------------------------
# 8. day_bootstrap_ci / stationary_block_bootstrap / cost_uncertainty
# ---------------------------------------------------------------------------

_LOWER_BOUND_GATES = ["day_bootstrap_ci", "stationary_block_bootstrap"]


@pytest.mark.parametrize("name", _LOWER_BOUND_GATES)
def test_lower_bound_gate_is_powered_for_clearly_negative_daily_mean_over_250_days(name):
    daily = list(_daily(51, 250, -1.0, 1.0))
    evidence = power.assess_fail(name, _result(daily), {}, {"ci_min": 0.0})
    assert evidence["powered"] is True
    assert evidence["upper_bound"] < 0.0
    assert evidence["threshold"] == 0.0


@pytest.mark.parametrize("spread", [0.1, 50.0])
@pytest.mark.parametrize("name", _LOWER_BOUND_GATES)
def test_lower_bound_gate_is_not_powered_for_positive_sample_mean_whatever_the_spread(name, spread):
    daily = _daily(52, 250, 1.0, spread)
    assert daily.mean() == pytest.approx(1.0)
    evidence = power.assess_fail(name, _result(list(daily)), {}, {"ci_min": 0.0})
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > float(daily.mean())


@pytest.mark.parametrize("name", _LOWER_BOUND_GATES)
def test_lower_bound_gate_is_not_powered_for_negative_mean_buried_in_a_wide_spread(name):
    daily = _daily(53, 250, -1.0, 50.0)  # upper bound -1 + 2.58 * 50 / sqrt(250) > 0
    evidence = power.assess_fail(name, _result(list(daily)), {}, {"ci_min": 0.0})
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > 0.0


@pytest.mark.parametrize("name", _LOWER_BOUND_GATES)
def test_lower_bound_gate_without_ci_min_is_not_powered_and_says_why(name):
    evidence = power.assess_fail(name, _result(list(_daily(51, 250, -1.0, 1.0))), {}, {"ci_lower": -1.0})
    assert evidence["powered"] is False
    assert "ci_min" in evidence["no_evidence"]


@pytest.mark.parametrize("n", [8, 60, 250])
@pytest.mark.parametrize("name", _LOWER_BOUND_GATES)
def test_lower_bound_gate_upper_bound_is_mean_plus_student_t_times_standard_error(name, n):
    daily = _daily(56, n, -1.0, 3.0)
    evidence = power.assess_fail(name, _result(list(daily)), {}, {"ci_min": 0.0})
    quantile = float(student_t.ppf(power.KILL_CONFIDENCE, n - 1))
    assert evidence["upper_bound"] == pytest.approx(-1.0 + quantile * evidence["standard_error"], rel=1e-9)
    assert evidence["upper_bound"] > -1.0 + power._Z * evidence["standard_error"]


def test_cost_uncertainty_is_powered_for_negative_traded_days_and_reads_threshold_pts():
    rows = _rows(_daily(54, 120, -5.0, 2.0), fills=10)
    evidence = power.assess_fail("cost_uncertainty", _result(rows), {}, {"threshold_pts": 0.0})
    assert evidence["powered"] is True
    assert evidence["upper_bound"] < 0.0
    assert evidence["threshold"] == 0.0


@pytest.mark.parametrize("threshold", [None, float("inf")])
def test_cost_uncertainty_without_a_finite_threshold_pts_is_not_powered_and_says_why(threshold):
    rows = _rows(_daily(54, 120, -5.0, 2.0), fills=10)
    evidence = power.assess_fail("cost_uncertainty", _result(rows), {}, {"threshold_pts": threshold})
    assert evidence["powered"] is False
    assert "threshold_pts" in evidence["no_evidence"]


def test_cost_uncertainty_five_traded_days_of_negative_pnl_are_not_powered_t_bound_is_wide():
    # Five losing days among 60 rows (the other 55 have fills == 0). The normal quantile would
    # call this a KILL; with 4 degrees of freedom the bound is above zero.
    losses = [-12.0, -30.0, -8.0, -25.0, -2.0]
    fills = [10 if i < 5 else 0 for i in range(60)]
    pnl = [*losses, *([0.0] * 55)]
    rows = _rows(pnl, fills=fills)
    evidence = power.assess_fail("cost_uncertainty", _result(rows), {}, {"threshold_pts": 0.0})
    mean, se = float(np.mean(losses)), evidence["standard_error"]
    assert mean < 0.0  # the point estimate fails the 0.0 floor
    assert mean + power._Z * se < 0.0  # ... and a normal-quantile bound would have powered it
    assert evidence["upper_bound"] > 0.0
    assert evidence["upper_bound"] > mean + power._Z * se
    assert evidence["upper_bound"] == pytest.approx(mean + float(student_t.ppf(power.KILL_CONFIDENCE, 4)) * se)
    assert evidence["powered"] is False


def test_cost_uncertainty_ignores_rows_with_zero_fills():
    # 120 traded days losing 5 pts a day; between them 120 idle days (fills == 0) carrying +1000.
    traded = _rows(_daily(55, 120, -5.0, 2.0), fills=10)
    idle = [
        {"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "pnl_pts": 1000.0, "trips": 0, "fills": 0}
        for i in range(120)
    ]
    rows = [*traded, *idle]
    only_traded = power.assess_fail("cost_uncertainty", _result(traded), {}, {"threshold_pts": 0.0})
    with_idle = power.assess_fail("cost_uncertainty", _result(rows), {}, {"threshold_pts": 0.0})
    assert with_idle["powered"] is True
    assert with_idle["upper_bound"] == pytest.approx(only_traded["upper_bound"], rel=1e-12)
    # The sibling gates do not filter: the same rows, idle days counted, are far from powered.
    unfiltered = power.assess_fail("day_bootstrap_ci", _result(rows), {}, {"ci_min": 0.0})
    assert unfiltered["powered"] is False and unfiltered["upper_bound"] > 0.0


# ---------------------------------------------------------------------------
# 9. fill_quality
# ---------------------------------------------------------------------------


def _fill_quality_metrics(rows: list[dict[str, Any]], **over: float) -> dict[str, float]:
    pnl_per_fill = sum(r["pnl_pts"] for r in rows) / sum(r["fills"] for r in rows)
    metrics = {
        "min_pnl_per_fill": 0.0,
        "pnl_per_fill": pnl_per_fill,
        "max_adverse_fill_pct": 40.0,
        "adverse_fill_pct": 30.0,
    }
    return {**metrics, **over}


def _no_adverse_keys(evidence: dict[str, Any]) -> bool:
    return not any(key.startswith("adverse_fill_pct") for key in evidence)


def test_fill_quality_is_powered_for_negative_pnl_per_fill_with_tight_spread():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=10)  # -2 pts per fill
    metrics = _fill_quality_metrics(rows)
    assert metrics["pnl_per_fill"] == pytest.approx(-2.0)
    evidence = power.assess_fail("fill_quality", _result(rows), {}, metrics)
    assert evidence["powered"] is True
    assert evidence["upper_bound"] < 0.0
    assert evidence["threshold"] == 0.0
    assert evidence["standard_error"] > 0.0
    assert _no_adverse_keys(evidence)
    assert "pnl_per_fill_upper_bound" not in evidence and "pnl_per_fill_threshold" not in evidence


def test_fill_quality_with_pnl_per_fill_inconsistent_with_the_rows_is_not_powered():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=10)
    evidence = power.assess_fail("fill_quality", _result(rows), {}, _fill_quality_metrics(rows, pnl_per_fill=-7.0))
    assert evidence["powered"] is False
    assert "does not match" in evidence["no_evidence"]


def test_fill_quality_pnl_leg_is_not_powered_when_the_spread_is_wide():
    rows = _rows(_daily(62, 120, -20.0, 400.0), fills=10)
    evidence = power.assess_fail("fill_quality", _result(rows), {}, _fill_quality_metrics(rows))
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > 0.0


@pytest.mark.parametrize(("adverse_pct", "days"), [(90.0, 250), (45.0, 60), (99.0, 400)])
def test_fill_quality_adverse_fill_share_alone_is_never_powered(adverse_pct, days):
    rows = _rows(_daily(63, days, 5.0, 1.0), fills=10)  # pnl leg healthy: only the adverse leg fails
    evidence = power.assess_fail(
        "fill_quality", _result(rows), {}, _fill_quality_metrics(rows, adverse_fill_pct=adverse_pct)
    )
    assert evidence["powered"] is False
    assert evidence["kind"] == power.ESTIMATE
    assert _no_adverse_keys(evidence)
    assert "upper_bound" not in evidence and "no_evidence" not in evidence


def test_fill_quality_fills_concentrated_on_one_day_do_not_power_the_adverse_leg():
    # Day 1 holds 1000 fills, the other 59 days 5 each; 62% adverse reported for the whole run.
    # One heavy day can carry that share, so it blocks a PASS but never kills.
    fills = [1000, *([5] * 59)]
    rows = _rows(_daily(67, 60, 5.0, 1.0), fills=fills)
    metrics = _fill_quality_metrics(rows, adverse_fill_pct=62.0)
    assert metrics["pnl_per_fill"] >= metrics["min_pnl_per_fill"]  # pnl leg healthy
    assert metrics["adverse_fill_pct"] > metrics["max_adverse_fill_pct"]  # the gate FAILs on the adverse leg
    evidence = power.assess_fail("fill_quality", _result(rows), {}, metrics)
    assert evidence["powered"] is False
    assert _no_adverse_keys(evidence)


def test_fill_quality_powered_pnl_leg_still_kills_when_the_adverse_leg_also_fails():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=10)
    evidence = power.assess_fail("fill_quality", _result(rows), {}, _fill_quality_metrics(rows, adverse_fill_pct=90.0))
    assert evidence["powered"] is True
    assert _no_adverse_keys(evidence)


def test_fill_quality_wide_pnl_leg_is_not_rescued_by_a_failing_adverse_leg():
    rows = _rows(_daily(66, 250, -20.0, 400.0), fills=10)  # pnl leg fails but is not provable
    evidence = power.assess_fail("fill_quality", _result(rows), {}, _fill_quality_metrics(rows, adverse_fill_pct=90.0))
    assert evidence["upper_bound"] > 0.0
    assert evidence["powered"] is False


def test_fill_quality_does_not_read_the_adverse_metrics():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=10)
    full = _fill_quality_metrics(rows, adverse_fill_pct=90.0)
    bare = {"min_pnl_per_fill": full["min_pnl_per_fill"], "pnl_per_fill": full["pnl_per_fill"]}
    assert power.assess_fail("fill_quality", _result(rows), {}, bare) == power.assess_fail(
        "fill_quality", _result(rows), {}, full
    )


def test_fill_quality_with_a_healthy_pnl_leg_returns_no_bound():
    rows = _rows(_daily(64, 60, 5.0, 1.0), fills=10)
    metrics = _fill_quality_metrics(rows)
    assert metrics["pnl_per_fill"] >= metrics["min_pnl_per_fill"]
    evidence = power.assess_fail("fill_quality", _result(rows), {}, metrics)
    assert evidence == {"kind": power.ESTIMATE, "confidence": power.KILL_CONFIDENCE, "powered": False}


def test_fill_quality_missing_min_pnl_per_fill_is_not_powered_and_says_why():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=10)
    metrics = _fill_quality_metrics(rows)
    del metrics["min_pnl_per_fill"]
    evidence = power.assess_fail("fill_quality", _result(rows), {}, metrics)
    assert evidence["powered"] is False
    assert "min_pnl_per_fill" in evidence["no_evidence"]


def test_fill_quality_rows_without_fills_are_not_powered_no_denominator():
    rows = _rows(_daily(61, 120, -20.0, 0.5), fills=0)
    metrics = {"min_pnl_per_fill": 0.0, "pnl_per_fill": -2.0}
    evidence = power.assess_fail("fill_quality", _result(rows), {}, metrics)
    assert evidence["powered"] is False
    assert "denominator" in evidence["no_evidence"]


# ---------------------------------------------------------------------------
# 10. evidence is JSON-serializable and ``powered`` is a real bool
# ---------------------------------------------------------------------------


_CORE_CHECKS = ("gate_c.sharpe_is", "gate_c.winning_day_pct", "gate_c.pnl_per_fill")
_CORE_THRESHOLD = {"gate_c.sharpe_is": 1.0, "gate_c.winning_day_pct": 60.0, "gate_c.pnl_per_fill": 2.0}


def _core_rows(daily_sharpe: float = -2.0, n: int = 250, seed: int = 81, sd: float = 1.0) -> list[dict[str, Any]]:
    """Dated daily rows with 10 fills a day, the given daily Sharpe and daily sample std ``sd`` (pts)."""
    return _rows(_daily(seed, n, daily_sharpe * sd, sd), fills=10)


def _core_value(name: str, rows: list[dict[str, Any]]) -> float:
    """The quantity a Gate C core check reports, recomputed from the rows the way the maker lane does."""
    pnl = np.array([r["pnl_pts"] for r in rows])
    if name == "gate_c.sharpe_is":
        return float(pnl.mean() / pnl.std(ddof=1) * _ANNUALIZE)
    if name == "gate_c.winning_day_pct":
        return float((pnl > 0).mean() * 100.0)
    return float(pnl.sum() / sum(r["fills"] for r in rows))


def _core_metrics(name: str, rows: list[dict[str, Any]], *, value: float | None = None) -> dict[str, Any]:
    return {"value": _core_value(name, rows) if value is None else value, "threshold": _CORE_THRESHOLD[name]}


def _evidence_cases() -> list[Any]:
    neg = list(_daily(71, 250, -1.0, 1.0))
    flat = list(_daily(72, 60, 0.9 / _ANNUALIZE, 1.0))
    edge_rows = _rows(_daily(73, 120, 0.0, 2.0), trips=5)
    fq_rows = _rows(_daily(74, 120, -20.0, 0.5), fills=10)
    cost_rows = _rows(_daily(75, 120, -5.0, 2.0), fills=10)
    core_rows = _core_rows()
    case = pytest.param
    return [
        case("sharpe_threshold", _result(neg), {}, {"threshold": 1.0}, id="sharpe-powered"),
        case("sharpe_threshold", _result(flat), {}, {"threshold": 1.0}, id="sharpe-unpowered"),
        case("sharpe_threshold", _result([1.0]), {}, {"threshold": 1.0}, id="sharpe-short"),
        case("sharpe_threshold", _result(neg), {}, {}, id="sharpe-no-threshold"),
        case("deflated_sharpe_maker", _result(neg), {}, {"deflated_min": 0.5, "penalty": 0.7}, id="dsr-powered"),
        case("deflated_sharpe_maker", _result(flat), {}, {"deflated_min": 0.5, "penalty": 0.0}, id="dsr-unpowered"),
        case("winning_day_pct", _result(list(_win_share_days(250, 40, 31))), {}, {"threshold": 60.0}, id="wdp-powered"),
        case(
            "winning_day_pct", _result(list(_win_share_days(60, 55, 32))), {}, {"threshold": 60.0}, id="wdp-unpowered"
        ),
        case("edge_per_round_trip", _result(edge_rows), {}, {"threshold_pts": 10.0}, id="edge-powered"),
        case("edge_per_round_trip", _result(list(neg)), {}, {"threshold_pts": 10.0}, id="edge-undated"),
        case("day_bootstrap_ci", _result(neg), {}, {"ci_min": 0.0}, id="dbci-powered"),
        case("stationary_block_bootstrap", _result(flat), {}, {"ci_min": 0.0}, id="sbb-unpowered"),
        case("cost_uncertainty", _result(cost_rows), {}, {"threshold_pts": 0.0}, id="cost-powered"),
        case("cost_uncertainty", _result(cost_rows), {}, {"threshold_pts": None}, id="cost-no-threshold"),
        case("fill_quality", _result(fq_rows), {}, _fill_quality_metrics(fq_rows), id="fq-powered"),
        case("fill_quality", _result(fq_rows), {}, _fill_quality_metrics(fq_rows, pnl_per_fill=-9.0), id="fq-mismatch"),
        case("max_drawdown", _result(neg), {}, {}, id="robustness"),
        case("gate_c.max_drawdown", _result(neg), {}, {"value": 0.4, "threshold": 0.15}, id="core-robustness"),
        case("fill_quality", _result(fq_rows), {}, {"min_pnl_per_fill": 0.0, "pnl_per_fill": 1.0}, id="fq-healthy"),
        *[
            case(name, _result(core_rows), {}, _core_metrics(name, core_rows), id=f"{name}-powered")
            for name in _CORE_CHECKS
        ],
        *[
            case(name, _result(core_rows), {}, _core_metrics(name, core_rows, value=99.0), id=f"{name}-mismatch")
            for name in _CORE_CHECKS
        ],
    ]


@pytest.mark.parametrize(("name", "result", "thresholds", "metrics"), _evidence_cases())
def test_assess_fail_evidence_is_json_serializable_with_a_real_bool_powered(name, result, thresholds, metrics):
    evidence = power.assess_fail(name, result, thresholds, metrics)
    assert evidence is not None
    assert type(evidence["powered"]) is bool
    assert evidence["kind"] in (power.ESTIMATE, power.ROBUSTNESS)
    round_tripped = json.loads(json.dumps(evidence, allow_nan=False))
    assert round_tripped == evidence


def test_every_estimate_gate_has_a_json_serializable_case():
    covered = {case.values[0] for case in _evidence_cases()}
    assert power.ESTIMATE_GATES <= covered


# ---------------------------------------------------------------------------
# 10b. Gate C's own maker checks reuse their twin's test when the value matches the rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", _CORE_CHECKS)
def test_core_check_is_powered_for_a_consistent_clearly_negative_250_day_series(name):
    rows = _core_rows()
    evidence = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows))
    assert evidence["kind"] == power.ESTIMATE
    assert evidence["powered"] is True
    assert evidence["upper_bound"] < _CORE_THRESHOLD[name]
    assert evidence["threshold"] == _CORE_THRESHOLD[name]


@pytest.mark.parametrize("name", _CORE_CHECKS)
def test_core_check_with_value_far_from_the_daily_rows_is_not_powered_no_evidence(name):
    # The same rows are powered when the reported value is theirs; a value that is not theirs
    # means the check measured something else, and the rows cannot speak for it.
    rows = _core_rows()
    honest = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows))
    off = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows, value=_core_value(name, rows) + 10.0))
    assert honest["powered"] is True
    assert off["powered"] is False
    assert "not what the daily rows give" in off["no_evidence"]


def test_core_sharpe_reported_minus_five_while_rows_give_plus_one_is_not_powered_no_evidence():
    rows = _core_rows(daily_sharpe=1.0 / _ANNUALIZE, n=250, seed=82)
    assert _core_value("gate_c.sharpe_is", rows) == pytest.approx(1.0)
    evidence = power.assess_fail("gate_c.sharpe_is", _result(rows), {}, {"value": -5.0, "threshold": 1.5})
    assert evidence["powered"] is False
    assert "not what the daily rows give" in evidence["no_evidence"]


@pytest.mark.parametrize("name", _CORE_CHECKS)
def test_core_check_value_within_two_percent_of_the_rows_is_accepted_beyond_is_not(name):
    rows = _core_rows()
    true = _core_value(name, rows)
    near = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows, value=true * 1.015))
    far = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows, value=true * 1.05))
    assert near["powered"] is True and "no_evidence" not in near
    assert far["powered"] is False and "no_evidence" in far


@pytest.mark.parametrize("name", _CORE_CHECKS)
def test_core_check_without_a_reported_value_is_not_powered_and_says_why(name):
    rows = _core_rows()
    evidence = power.assess_fail(name, _result(rows), {}, {"value": None, "threshold": _CORE_THRESHOLD[name]})
    assert evidence["powered"] is False
    assert "value" in evidence["no_evidence"]


@pytest.mark.parametrize("name", _CORE_CHECKS)
def test_core_check_with_a_consistent_weak_60_day_series_is_not_powered(name):
    rows = _core_rows(daily_sharpe=-0.05, n=60, seed=83, sd=100.0)  # wide enough in pts for the pnl-per-fill bound
    evidence = power.assess_fail(name, _result(rows), {}, _core_metrics(name, rows))
    assert "no_evidence" not in evidence
    assert evidence["powered"] is False
    assert evidence["upper_bound"] > _CORE_THRESHOLD[name]


def test_core_max_drawdown_is_a_robustness_check_never_powered():
    rows = _core_rows()
    evidence = power.assess_fail("gate_c.max_drawdown", _result(rows), {}, {"value": 0.9, "threshold": 0.15})
    assert evidence == {"powered": False, "kind": "robustness"}


# ---------------------------------------------------------------------------
# 10c. assess_fail never raises: a broken evidence test is "no evidence", not an error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [KeyError("missing"), AttributeError("no attribute"), AttributeError(), RuntimeError("boom"), IndexError()],
    ids=["KeyError", "AttributeError", "AttributeError-no-message", "RuntimeError", "IndexError-no-message"],
)
def test_assess_fail_returns_not_powered_with_a_reason_when_the_evidence_test_raises(monkeypatch, exc):
    def broken(result, thresholds, metrics):
        raise exc

    monkeypatch.setitem(power._ESTIMATE_TESTS, "sharpe_threshold", broken)
    evidence = power.assess_fail("sharpe_threshold", _result(list(_daily(1, 250, -1.0, 1.0))), {}, {"threshold": 1.0})
    assert evidence["powered"] is False
    assert evidence["kind"] == power.ESTIMATE
    assert evidence["no_evidence"] and isinstance(evidence["no_evidence"], str)
    assert evidence["no_evidence"] == (str(exc) or type(exc).__name__)


# ---------------------------------------------------------------------------
# 11. derive_verdict under rules v2
# ---------------------------------------------------------------------------

_SAMPLE = "min_sample_size"


def _fail(name: str, **kw: Any) -> dict[str, Any]:
    return check_entry(name, Outcome.FAIL, **kw)


def test_derive_verdict_powered_fail_on_short_sample_is_needs_more_days_not_kill():
    entries = [
        check_entry(_SAMPLE, Outcome.INSUFFICIENT_SAMPLE, metrics={"required_n": 60}),
        _fail("edge_per_round_trip", powered=True),
    ]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "edge_per_round_trip"})
    assert verdict.verdict is Verdict.NEEDS_MORE_DAYS
    assert verdict.verdict is not Verdict.KILL
    assert verdict.required_n == 60
    assert verdict.reasons == (_SAMPLE,)


def test_derive_verdict_underpowered_fail_with_adequate_sample_is_inconclusive():
    entries = [check_entry(_SAMPLE, Outcome.PASS), _fail("winning_day_pct", powered=False)]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "winning_day_pct"})
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert verdict.reasons == ("winning_day_pct:underpowered",)
    assert verdict.failing == ("winning_day_pct",)


def test_derive_verdict_fail_without_powered_key_is_kill_once_sample_passes():
    # A check with no evidence test keeps the v1 stand-in: the sample gate alone decides.
    entry = _fail("ic_evaluation")
    assert "powered" not in entry
    verdict = derive_verdict([check_entry(_SAMPLE, Outcome.PASS), entry], blocking={_SAMPLE, "ic_evaluation"})
    assert verdict.verdict is Verdict.KILL
    assert verdict.reasons == ("ic_evaluation",)


def test_derive_verdict_fail_without_powered_key_is_not_kill_when_sample_is_short():
    entries = [check_entry(_SAMPLE, Outcome.INSUFFICIENT_SAMPLE, metrics={"required_n": 90}), _fail("ic_evaluation")]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "ic_evaluation"})
    assert verdict.verdict is Verdict.NEEDS_MORE_DAYS


def test_derive_verdict_two_fails_kill_names_only_the_powered_one():
    entries = [
        check_entry(_SAMPLE, Outcome.PASS),
        _fail("weak_gate", powered=False),
        _fail("strong_gate", powered=True),
    ]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "weak_gate", "strong_gate"})
    assert verdict.verdict is Verdict.KILL
    assert verdict.reasons == ("strong_gate",)
    assert set(verdict.failing) == {"weak_gate", "strong_gate"}


def test_derive_verdict_run_level_powered_true_does_not_override_an_entry_that_is_not_powered():
    entries = [check_entry(_SAMPLE, Outcome.INSUFFICIENT_SAMPLE), _fail("winning_day_pct", powered=False)]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "winning_day_pct"}, powered=True)
    assert verdict.verdict is not Verdict.KILL
    assert "winning_day_pct:underpowered" in verdict.reasons


def test_derive_verdict_run_level_powered_true_with_entry_not_powered_is_inconclusive():
    entries = [_fail("winning_day_pct", powered=False)]
    verdict = derive_verdict(entries, blocking={"winning_day_pct"}, powered=True)
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert verdict.reasons == ("winning_day_pct:underpowered",)


def test_derive_verdict_run_level_powered_true_kills_a_fail_without_powered_key():
    verdict = derive_verdict([_fail("ic_evaluation")], blocking={"ic_evaluation"}, powered=True)
    assert verdict.verdict is Verdict.KILL


def test_derive_verdict_run_level_powered_false_blocks_a_powered_entry_from_killing():
    entries = [check_entry(_SAMPLE, Outcome.PASS), _fail("winning_day_pct", powered=True)]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "winning_day_pct"}, powered=False)
    assert verdict.verdict is Verdict.INCONCLUSIVE


def _robustness_fail(name: str) -> dict[str, Any]:
    return _fail(name, powered=False) | {"evidence": {"kind": "robustness", "powered": False}}


def _estimate_fail(name: str) -> dict[str, Any]:
    return _fail(name, powered=False) | {"evidence": {"kind": "estimate", "powered": False}}


def test_derive_verdict_robustness_fail_is_inconclusive_with_a_not_robust_reason():
    entries = [check_entry(_SAMPLE, Outcome.PASS), _robustness_fail("max_drawdown")]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "max_drawdown"})
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert verdict.reasons == ("max_drawdown:not_robust",)
    assert verdict.failing == ("max_drawdown",)


def test_derive_verdict_mixed_robustness_and_estimate_fails_give_both_labels():
    entries = [
        check_entry(_SAMPLE, Outcome.PASS),
        _robustness_fail("max_drawdown"),
        _estimate_fail("winning_day_pct"),
    ]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "max_drawdown", "winning_day_pct"})
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert verdict.reasons == ("max_drawdown:not_robust", "winning_day_pct:underpowered")


def test_derive_verdict_fail_without_evidence_or_with_unrelated_evidence_is_labelled_underpowered():
    entries = [
        check_entry(_SAMPLE, Outcome.PASS),
        _fail("bare", powered=False),
        _fail("odd", powered=False) | {"evidence": "not a mapping"},
    ]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "bare", "odd"})
    assert verdict.reasons == ("bare:underpowered", "odd:underpowered")


def test_derive_verdict_robustness_evidence_on_a_non_fail_outcome_is_not_labelled_not_robust():
    entry = check_entry("g", Outcome.INSUFFICIENT_SAMPLE) | {"evidence": {"kind": "robustness"}}
    verdict = derive_verdict([entry], blocking={"g"})
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert verdict.reasons == ("g:underpowered",)


def test_derive_verdict_not_robust_fail_does_not_stop_a_powered_fail_from_killing():
    entries = [
        check_entry(_SAMPLE, Outcome.PASS),
        _robustness_fail("max_drawdown"),
        _fail("winning_day_pct", powered=True),
    ]
    verdict = derive_verdict(entries, blocking={_SAMPLE, "max_drawdown", "winning_day_pct"})
    assert verdict.verdict is Verdict.KILL
    assert verdict.reasons == ("winning_day_pct",)


def test_check_entry_records_powered_only_when_given():
    assert "powered" not in check_entry("g", Outcome.FAIL)
    assert check_entry("g", Outcome.FAIL, powered=False)["powered"] is False
    assert check_entry("g", Outcome.FAIL, powered=True)["powered"] is True


# ---------------------------------------------------------------------------
# 12. end to end: the strict Gate C judge on synthetic worlds with a known edge
# ---------------------------------------------------------------------------

_WORLD_CLASSES = ("null", "null_wide", "above_bar_sr2", "above_bar_sr8")
_FULL_DAYS = (60, 250)
_SHORT_DAYS = 40
_WORLDS_PER_CELL = 4
_SHORT_WORLDS_PER_CELL = 3

World = tuple[list[dict[str, Any]], VerdictResult]


@pytest.fixture(scope="module")
def judge_setup() -> SimpleNamespace:
    """The benchmark spec, its strict profile and the profile's maker thresholds."""
    spec = cw.load_spec(SPEC_PATH)
    profile = load_profile(oc._profile_path(spec))
    return SimpleNamespace(
        spec=spec, profile=profile, thresholds=profile.thresholds_for(strategy_type=spec.strategy_type)
    )


def _world_payload(setup: SimpleNamespace, cls: str, days: int, index: int) -> dict[str, Any]:
    trips = oc.class_trips(setup.spec, "single_submission", setup.spec.classes[cls], days, index)
    return cw.build_payload(trips, days, setup.spec.cost_pts_per_trip, f"single_submission:{cls}")


def _core_checks(payload: dict[str, Any], thresholds: dict[str, Any]) -> list[dict[str, Any]]:
    """Gate C's maker core checks for a world, from its daily rows the way the maker lane reports them."""
    rows = payload["daily_pnl"]
    pnl = np.array([r["pnl_pts"] for r in rows])
    equity = np.cumsum(pnl)
    peak = np.maximum.accumulate(equity)
    return _maker_core_checks(
        sharpe_is=float(pnl.mean() / pnl.std(ddof=1) * _ANNUALIZE),
        winning_day_pct=float((pnl > 0).mean() * 100.0),
        pnl_per_fill=float(pnl.sum() / sum(r["fills"] for r in rows)),
        max_drawdown=float((peak - equity).max() / max(float(peak.max()), 1.0)),  # fraction of peak equity
        total_fills=sum(r["fills"] for r in rows),
        thresholds=thresholds,
    )


def _judge(setup: SimpleNamespace, payload: dict[str, Any], core_checks: list[dict[str, Any]] | None = None):
    return _invoke_sub_gates_with_verdict(
        strategy_type=setup.spec.strategy_type,
        result_payload=payload,
        thresholds=setup.thresholds,
        profile=setup.profile,
        core_checks=core_checks,
    )


@pytest.fixture(scope="module")
def judged_worlds(judge_setup) -> dict[tuple[str, int, int], World]:
    """(class, days, index) -> (check entries incl. failing core checks, verdict), core checks included."""
    cells = [(cls, days, _WORLDS_PER_CELL) for cls in _WORLD_CLASSES for days in _FULL_DAYS]
    cells += [(cls, _SHORT_DAYS, _SHORT_WORLDS_PER_CELL) for cls in _WORLD_CLASSES]
    worlds: dict[tuple[str, int, int], World] = {}
    for cls, days, count in cells:
        for index in range(count):
            payload = _world_payload(judge_setup, cls, days, index)
            advisory, blocking, verdict = _judge(judge_setup, payload, _core_checks(payload, judge_setup.thresholds))
            core_failed = [e for e in blocking["failing"] if e["name"].startswith("gate_c.")]
            worlds[(cls, days, index)] = ([*advisory, *core_failed], verdict)
    return worlds


def _failed(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if e["outcome"] == Outcome.FAIL.value]


def test_judged_worlds_cover_at_least_thirty_worlds_at_60_and_250_days(judged_worlds):
    full = [key for key in judged_worlds if key[1] in _FULL_DAYS]
    assert len(full) >= 30
    assert {key[0] for key in full} == set(_WORLD_CLASSES) and {key[1] for key in full} == set(_FULL_DAYS)


def test_gate_c_entries_carry_powered_and_evidence_only_when_the_outcome_is_fail(judged_worlds):
    seen_powered = 0
    for (cls, days, index), (entries, _) in judged_worlds.items():
        for entry in entries:
            carries = "powered" in entry or "evidence" in entry
            if carries:
                seen_powered += 1
                assert entry["outcome"] == Outcome.FAIL.value, (cls, days, index, entry["name"])
                assert "powered" in entry and "evidence" in entry
                assert type(entry["powered"]) is bool
                assert entry["evidence"]["powered"] is entry["powered"]
                json.dumps(entry["evidence"], allow_nan=False)
            elif entry["outcome"] == Outcome.FAIL.value:
                # A FAIL without evidence is a check no evidence test classifies.
                assert entry["name"] not in power.ESTIMATE_GATES | power.ROBUSTNESS_GATES
    assert seen_powered > 0


def test_gate_c_failing_core_checks_carry_evidence_like_the_sub_gates(judged_worlds):
    core_fails = [
        (k, e) for k, (entries, _) in judged_worlds.items() for e in _failed(entries) if e["name"].startswith("gate_c.")
    ]
    assert {e["name"] for _, e in core_fails} >= {"gate_c.sharpe_is", "gate_c.winning_day_pct", "gate_c.max_drawdown"}
    for key, entry in core_fails:
        assert type(entry["powered"]) is bool and entry["evidence"]["kind"] in (power.ESTIMATE, power.ROBUSTNESS), key
        assert (entry["evidence"]["kind"] == power.ROBUSTNESS) == (entry["name"] in power.ROBUSTNESS_GATES), key


def test_gate_c_robustness_gate_fail_is_never_powered(judged_worlds):
    robustness_fails = 0
    for (cls, days, index), (entries, _) in judged_worlds.items():
        for entry in _failed(entries):
            if entry["name"] in power.ROBUSTNESS_GATES:
                robustness_fails += 1
                assert entry["powered"] is False, (cls, days, index, entry["name"])
                assert entry["evidence"]["kind"] == power.ROBUSTNESS
    assert robustness_fails > 0


def test_gate_c_estimate_gate_fail_always_carries_estimate_evidence(judged_worlds):
    estimate_fails = 0
    for (cls, days, index), (entries, _) in judged_worlds.items():
        for entry in _failed(entries):
            if entry["name"] in power.ESTIMATE_GATES:
                estimate_fails += 1
                assert entry["evidence"]["kind"] == power.ESTIMATE, (cls, days, index, entry["name"])
                assert entry["evidence"]["confidence"] == power.KILL_CONFIDENCE
    assert estimate_fails > 0


def test_gate_c_kill_reasons_are_all_estimate_gates(judged_worlds):
    kills = [(key, verdict) for key, (_, verdict) in judged_worlds.items() if verdict.verdict is Verdict.KILL]
    assert kills
    for key, verdict in kills:
        assert verdict.reasons, key
        assert set(verdict.reasons) <= power.ESTIMATE_GATES, (key, verdict.reasons)


def test_gate_c_kill_reason_is_a_fail_entry_whose_evidence_is_powered(judged_worlds):
    for key, (entries, verdict) in judged_worlds.items():
        if verdict.verdict is not Verdict.KILL:
            continue
        by_name = {e["name"]: e for e in entries}
        assert verdict.outcomes[_SAMPLE] == Outcome.PASS.value, key
        for name in verdict.reasons:
            assert by_name[name]["outcome"] == Outcome.FAIL.value
            assert by_name[name]["powered"] is True, (key, name)


def test_gate_c_inconclusive_reasons_are_underpowered_or_not_robust_matching_the_entry_kind(judged_worlds):
    inconclusive = [(k, e, v) for k, (e, v) in judged_worlds.items() if v.verdict is Verdict.INCONCLUSIVE]
    assert inconclusive
    suffixes = set()
    for key, entries, verdict in inconclusive:
        by_name = {e["name"]: e for e in entries}
        for reason in verdict.reasons:
            name, _, suffix = reason.partition(":")
            suffixes.add(suffix)
            assert suffix in ("underpowered", "not_robust"), (key, reason)
            entry = by_name[name]
            assert entry.get("powered") is not True, (key, name)
            kind = (entry.get("evidence") or {}).get("kind")
            assert (suffix == "not_robust") == (entry["outcome"] == Outcome.FAIL.value and kind == power.ROBUSTNESS), (
                key,
                reason,
            )
    assert suffixes == {"underpowered", "not_robust"}  # the worlds exercise both labels


def test_gate_c_forty_day_world_is_never_kill_and_never_pass(judged_worlds):
    short = {key: world for key, world in judged_worlds.items() if key[1] == _SHORT_DAYS}
    assert len(short) == len(_WORLD_CLASSES) * _SHORT_WORLDS_PER_CELL
    for key, (_, verdict) in short.items():
        assert verdict.verdict not in (Verdict.KILL, Verdict.PASS), key
        assert verdict.outcomes[_SAMPLE] != Outcome.PASS.value, key


def test_gate_c_forty_day_worlds_have_powered_entries_yet_none_kills(judged_worlds):
    # The sample gate, not the evidence, is what holds a short world back.
    powered_entries = 0
    for key, (entries, verdict) in judged_worlds.items():
        if key[1] != _SHORT_DAYS:
            continue
        powered_entries += sum(1 for e in entries if e.get("powered") is True)
        assert verdict.verdict is not Verdict.KILL, key
    assert powered_entries > 0


def test_gate_c_null_world_at_250_days_is_kill(judged_worlds):
    entries, verdict = judged_worlds[("null", 250, 0)]
    assert verdict.verdict is Verdict.KILL
    assert verdict.outcomes[_SAMPLE] == Outcome.PASS.value
    assert verdict.reasons
    by_name = {e["name"]: e for e in entries}
    assert all(by_name[name]["powered"] is True for name in verdict.reasons)


def test_gate_c_null_world_at_250_days_is_killed_by_powered_core_checks_as_well(judged_worlds):
    entries, verdict = judged_worlds[("null", 250, 0)]
    by_name = {e["name"]: e for e in entries}
    assert {"gate_c.winning_day_pct", "gate_c.pnl_per_fill"} <= set(verdict.reasons)
    assert by_name["gate_c.winning_day_pct"]["powered"] is True
    assert by_name["gate_c.pnl_per_fill"]["powered"] is True
    assert by_name["gate_c.max_drawdown"]["powered"] is False and "gate_c.max_drawdown" not in verdict.reasons


def test_gate_c_strong_edge_world_at_60_days_that_fails_a_gate_is_inconclusive_not_kill(judged_worlds):
    entries, verdict = judged_worlds[("above_bar_sr8", 60, 0)]
    failed = _failed(entries)
    assert failed  # it fails at least one gate ...
    assert verdict.verdict is Verdict.INCONCLUSIVE  # ... and that is not enough to kill it
    assert verdict.verdict is not Verdict.KILL
    assert all(entry["powered"] is False for entry in failed)
    assert all(reason.endswith((":underpowered", ":not_robust")) for reason in verdict.reasons)


def test_gate_c_unpowered_core_check_fails_keep_a_world_inconclusive(judge_setup):
    payload = _world_payload(judge_setup, "above_bar_sr8", 60, 0)
    core = _core_checks(payload, judge_setup.thresholds)
    advisory, blocking, verdict = _judge(judge_setup, payload, core)
    failing_core = {e["name"]: e for e in blocking["failing"] if e["name"].startswith("gate_c.")}
    assert {"gate_c.winning_day_pct", "gate_c.max_drawdown"} <= set(failing_core)  # the core checks do fail here
    assert verdict.verdict is Verdict.INCONCLUSIVE
    assert all(entry["powered"] is False for entry in failing_core.values())
    assert failing_core["gate_c.winning_day_pct"]["evidence"]["kind"] == power.ESTIMATE
    assert failing_core["gate_c.max_drawdown"]["evidence"]["kind"] == power.ROBUSTNESS
    assert "gate_c.winning_day_pct:underpowered" in verdict.reasons
    assert "gate_c.max_drawdown:not_robust" in verdict.reasons
    # Without an evidence test on the core checks (the v1 stand-in) the same entries kill the world.
    names = set(judge_setup.profile.blocking_sub_gates) | {c["name"] for c in core}
    legacy = derive_verdict([*advisory, *core], blocking=names, deferrable=dict(judge_setup.profile.deferrable))
    assert legacy.verdict is Verdict.KILL


def test_gate_c_core_checks_list_of_the_caller_is_not_mutated(judge_setup):
    payload = _world_payload(judge_setup, "null", 250, 0)
    core = _core_checks(payload, judge_setup.thresholds)
    before = copy.deepcopy(core)
    _, blocking, _ = _judge(judge_setup, payload, core)
    assert any(e["name"].startswith("gate_c.") and "powered" in e for e in blocking["failing"])  # evidence was attached
    assert core == before
    assert all("powered" not in check and "evidence" not in check for check in core)


@pytest.mark.parametrize("exc", [KeyError("boom"), AttributeError("boom")], ids=["KeyError", "AttributeError"])
def test_gate_c_entry_stays_fail_not_error_when_its_evidence_test_raises(judge_setup, monkeypatch, exc):
    def broken(result, thresholds, metrics):
        raise exc

    monkeypatch.setitem(power._ESTIMATE_TESTS, "sharpe_threshold", broken)
    monkeypatch.setitem(power._ESTIMATE_TESTS, "gate_c.sharpe_is", broken)
    payload = _world_payload(judge_setup, "null", 250, 0)
    advisory, blocking, verdict = _judge(judge_setup, payload, _core_checks(payload, judge_setup.thresholds))
    entry = next(e for e in advisory if e["name"] == "sharpe_threshold")
    core_entry = next(e for e in blocking["failing"] if e["name"] == "gate_c.sharpe_is")
    for checked in (entry, core_entry):
        assert checked["outcome"] == Outcome.FAIL.value and not checked.get("error")
        assert checked["powered"] is False
        assert checked["evidence"]["no_evidence"] == str(exc)
    assert verdict.verdict is not Verdict.INVALID
    assert verdict.outcomes["sharpe_threshold"] == Outcome.FAIL.value
    assert verdict.outcomes["gate_c.sharpe_is"] == Outcome.FAIL.value
    assert {"sharpe_threshold", "gate_c.sharpe_is"}.isdisjoint(verdict.reasons)  # not powered, so not a reason to kill
    assert verdict.verdict is Verdict.KILL  # the other, measurable FAILs still decide
