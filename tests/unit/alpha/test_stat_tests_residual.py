"""Residual coverage for hft_platform.alpha._stat_tests: degenerate samples and optional-dependency paths."""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from typing import Any

import numpy as np
import pytest
from scipy import stats as scipy_stats

from hft_platform.alpha import _stat_tests
from hft_platform.alpha._stat_tests import (
    _check_monotonic_ic,
    _check_non_overlapping_ic,
    _evaluate_oos_statistical_tests,
    _evaluate_trend_contamination,
    _run_bds_independence_test,
)


def _walk(n: int, seed: int) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    signal = rng.normal(size=n)
    mid = 100.0 + np.cumsum(rng.normal(size=n))
    return signal, mid


def _install_fake_bds(monkeypatch: pytest.MonkeyPatch, module_name: str, bds: Callable[..., Any]) -> None:
    fake = types.ModuleType(module_name)
    fake.bds = bds
    monkeypatch.setitem(sys.modules, module_name, fake)


def test_oos_tests_all_zero_returns_have_no_signal_and_unit_pvalues():
    result = _evaluate_oos_statistical_tests(
        np.zeros(30),
        pvalue_threshold=0.05,
        min_tests_pass=1,
        bootstrap_samples=100,
    )

    tests = result["tests"]
    assert result["passed"] is False
    assert result["tests_passed"] == 0
    assert tests["ttest_mean_gt_zero"] == {"pvalue": 1.0, "pass": False}
    assert tests["wilcoxon_gt_zero"] == {"pvalue": 1.0, "pass": False}
    assert tests["sign_test_gt_half"] == {"pvalue": 1.0, "pass": False}
    assert tests["bootstrap_ci_mean"]["pass"] is False
    assert result["mean_return"] == 0.0
    assert result["std_return"] == 0.0


def test_oos_tests_wilcoxon_value_error_is_treated_as_failed_test_not_crash(monkeypatch: pytest.MonkeyPatch):
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("zero_method wilcox with no usable differences")

    monkeypatch.setattr(_stat_tests.stats, "wilcoxon", refuse)
    returns = np.abs(np.random.default_rng(3).normal(0.002, 0.001, size=40)) + 0.0005

    result = _evaluate_oos_statistical_tests(
        returns,
        pvalue_threshold=0.05,
        min_tests_pass=1,
        bootstrap_samples=100,
    )

    assert result["tests"]["wilcoxon_gt_zero"] == {"pvalue": 1.0, "pass": False}
    assert result["tests"]["sign_test_gt_half"]["pass"] is True
    assert result["passed"] is True
    assert result["tests_passed"] >= 1


@pytest.mark.parametrize("module_name", ["statsmodels.tsa.stattools", "statsmodels.stats.stattools"])
def test_bds_uses_statsmodels_when_importable_from_either_location(monkeypatch: pytest.MonkeyPatch, module_name: str):
    calls: list[dict[str, Any]] = []

    def fake_bds(sample: np.ndarray, max_dim: int, epsilon: float) -> tuple[np.ndarray, np.ndarray]:
        calls.append({"n": sample.size, "max_dim": max_dim, "epsilon": epsilon})
        return np.array([1.1, 2.5]), np.array([0.4, 0.01])

    if module_name == "statsmodels.stats.stattools":
        monkeypatch.setitem(sys.modules, "statsmodels.tsa.stattools", None)
    _install_fake_bds(monkeypatch, module_name, fake_bds)
    sample = np.random.default_rng(11).normal(size=80)

    result = _run_bds_independence_test(arr=sample, pvalue_threshold=0.05)

    assert calls == [{"n": 80, "max_dim": 2, "epsilon": pytest.approx(0.7 * float(np.std(sample)))}]
    assert result["method"] == "statsmodels_bds"
    assert result["available"] is True
    assert result["statistic"] == 2.5
    assert result["pvalue"] == 0.01
    assert result["reject_iid"] is True
    assert result["pass"] is False
    assert result["null_hypothesis"] == "iid"
    assert result["sample_count"] == 80


@pytest.mark.parametrize(
    ("pvals", "stats_out", "expect_p", "expect_stat_nan", "expect_pass"),
    [
        (np.array([0.9, 0.5]), np.array([0.1, 0.2]), 0.5, False, True),
        (np.array([0.5, 0.05]), np.array([0.1, 0.2]), 0.05, False, False),
        (np.array([]), np.array([]), 1.0, True, True),
        (np.array([0.3, np.nan]), np.array([0.1, 0.2]), 1.0, False, True),
    ],
    ids=["above_threshold", "at_threshold_rejects", "empty_outputs", "nan_pvalue"],
)
def test_bds_statsmodels_result_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
    pvals: np.ndarray,
    stats_out: np.ndarray,
    expect_p: float,
    expect_stat_nan: bool,
    expect_pass: bool,
):
    _install_fake_bds(monkeypatch, "statsmodels.tsa.stattools", lambda sample, max_dim, epsilon: (stats_out, pvals))
    sample = np.random.default_rng(5).normal(size=60)

    result = _run_bds_independence_test(arr=sample, pvalue_threshold=0.05)

    assert result["method"] == "statsmodels_bds"
    assert result["pvalue"] == expect_p
    assert bool(np.isnan(result["statistic"])) is expect_stat_nan
    assert result["pass"] is expect_pass
    assert result["reject_iid"] is (not expect_pass)


def test_bds_failure_inside_statsmodels_falls_back_to_permutation_proxy(monkeypatch: pytest.MonkeyPatch):
    def broken(sample: np.ndarray, max_dim: int, epsilon: float) -> Any:
        raise RuntimeError("bds blew up")

    _install_fake_bds(monkeypatch, "statsmodels.tsa.stattools", broken)

    result = _run_bds_independence_test(arr=np.random.default_rng(2).normal(size=60), pvalue_threshold=0.05)

    assert result["method"] == "bds_proxy_permutation"
    assert result["note"] == "statsmodels_bds_unavailable_using_proxy"
    assert result["draws"] == 200


def test_monotonic_check_marks_horizon_without_enough_pairs_as_nan():
    signal, mid = _walk(30, seed=1)

    result = _check_monotonic_ic(signal, mid, 30, [1, 15])

    assert result["horizons"] == [1, 15]
    assert np.isfinite(result["ics"][0])
    assert np.isnan(result["ics"][1])
    assert result["is_monotonic"] is False
    assert result["pass"] is True


def test_non_overlapping_check_with_too_few_subsamples_reports_zero_and_full_drop():
    signal, mid = _walk(100, seed=4)

    result = _check_non_overlapping_ic(signal, mid, 100, horizon=10, drop_threshold=0.6)

    forward = (mid[10:] - mid[:-10]) / mid[:-10]
    expected_overlapping = scipy_stats.spearmanr(signal[:90], forward).statistic
    assert result["non_overlapping_ic"] == 0.0
    assert result["overlapping_ic"] == pytest.approx(expected_overlapping)
    assert result["drop_pct"] == 1.0
    assert result["warn"] is True
    assert result["blocking"] is False


def test_non_overlapping_check_uses_zero_return_for_zero_priced_anchor():
    n = 250
    signal, mid = _walk(n, seed=8)
    mid[0] = 0.0

    result = _check_non_overlapping_ic(signal, mid, n, horizon=10, drop_threshold=0.6)

    sampled = np.arange(0, n - 10, 10)
    forward = np.zeros(sampled.size)
    forward[1:] = (mid[sampled[1:] + 10] - mid[sampled[1:]]) / mid[sampled[1:]]
    expected = scipy_stats.spearmanr(signal[sampled], forward).statistic
    assert result["non_overlapping_ic"] == pytest.approx(expected)
    assert np.isfinite(result["overlapping_ic"])


def test_non_overlapping_check_without_ten_finite_subsamples_keeps_zero_non_overlap_ic():
    n = 250
    signal, mid = _walk(n, seed=9)
    sampled = np.arange(0, n - 10, 10)
    signal[sampled[:16]] = np.nan

    result = _check_non_overlapping_ic(signal, mid, n, horizon=10, drop_threshold=0.6)

    finite = np.isfinite(signal)
    forward = np.full(n, np.nan)
    forward[: n - 10] = (mid[10:] - mid[:-10]) / mid[:-10]
    valid = finite & np.isfinite(forward)
    assert result["non_overlapping_ic"] == 0.0
    assert result["overlapping_ic"] == pytest.approx(scipy_stats.spearmanr(signal[valid], forward[valid]).statistic)
    assert result["drop_pct"] == 1.0


def test_non_overlapping_check_without_twenty_finite_pairs_reports_no_drop():
    n = 250
    signal, mid = _walk(n, seed=10)
    keep = np.arange(0, 15)
    masked = np.full(n, np.nan)
    masked[keep] = signal[keep]

    result = _check_non_overlapping_ic(masked, mid, n, horizon=10, drop_threshold=0.0)

    assert result["overlapping_ic"] == 0.0
    assert result["non_overlapping_ic"] == 0.0
    assert result["drop_pct"] == 0.0
    assert result["warn"] is False


def test_trend_contamination_reports_non_overlap_drop_as_advisory_only():
    signal, mid = _walk(100, seed=21)

    result = _evaluate_trend_contamination(
        signal,
        mid,
        horizons=[1, 5, 10],
        detrend_window=20,
        detrended_ic_threshold=0.0,
        non_overlap_horizon=10,
        non_overlap_drop_threshold=0.6,
    )

    assert result["non_overlapping_ic"]["warn"] is True
    assert result["non_overlapping_ic"]["blocking"] is False
    assert "non-overlapping IC drop 100.0% (advisory)" in result["detail"]
    assert result["passed"] is (result["monotonic_ic"]["pass"] and result["detrended_ic"]["pass"])
