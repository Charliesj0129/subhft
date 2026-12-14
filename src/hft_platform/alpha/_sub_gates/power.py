"""Is a blocking FAIL powered? The evidence tests behind verdict rules v2.

A KILL is permanent, so it needs more than a point estimate on the wrong side
of a threshold. ``assess_fail`` looks at one sub-gate FAIL and says whether the
run's own data shows the gated quantity to be below its threshold:

* **Estimate gates** (Sharpe, winning days, edge per trip, the lower-bound
  gates on mean daily PnL, pnl per fill) are powered when the one-sided
  ``KILL_CONFIDENCE`` bound of the estimate, taken on the side that favours
  the candidate, still fails the threshold. Bounds use the Student-t quantile
  for the number of days read; standard errors are widened for serial
  correlation across days and never narrowed by it.
* **Robustness gates** (drawdown, dominance, concentration, monthly spread,
  inventory and parity checks) describe the sample that was drawn. A failure
  says the evidence is fragile, which blocks a PASS; it does not show that
  more data would fail too, so it is never powered on its own.

Gate C's own maker checks (``gate_c.sharpe_is`` and its siblings) gate the
same quantities as their sub-gate twins and get the same tests, provided the
value they report is the one the daily rows give.

A check that is not listed here gets no answer (``None``) and keeps the v1
stand-in: its FAIL is powered when the sample gate passed.

Thresholds are read from the metrics the gate itself reported, so this module
cannot drift from the comparison the gate made. No thresholds live here.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any

import numpy as np
from scipy.stats import norm
from scipy.stats import t as student_t

from hft_platform.alpha._sub_gates.common import _to_daily_series, _to_traded_daily_series
from hft_platform.alpha.stats import sample_skew_kurtosis

# One-sided confidence a FAIL must reach before it can kill.
KILL_CONFIDENCE = 0.995
_Z = float(norm.ppf(KILL_CONFIDENCE))
_TRADING_DAYS_PER_YEAR = 252.0
# Lags (trading days) of serial correlation the standard errors allow for,
# unless the thresholds carry the profile's own block size.
_DEFAULT_LAGS = 5

ESTIMATE = "estimate"
ROBUSTNESS = "robustness"

ROBUSTNESS_GATES = frozenset(
    {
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
)
# How far a Gate C core value may sit from the same quantity recomputed from
# the daily rows and still be treated as that quantity.
_CORE_VALUE_REL_TOL = 0.02


class _NoEvidence(Exception):
    """The inputs an evidence test needs are missing or degenerate."""


def _lags(thresholds: Mapping[str, Any]) -> int:
    return max(1, int(thresholds.get("block_bootstrap_block_size_days", _DEFAULT_LAGS)))


def _threshold(metrics: Mapping[str, Any], key: str) -> float:
    value = metrics.get(key)
    if value is None or not math.isfinite(float(value)):
        raise _NoEvidence(f"gate reported no {key}")
    return float(value)


def _t(n: int) -> float:
    """One-sided ``KILL_CONFIDENCE`` Student-t quantile for a bound built from ``n`` days."""
    return float(student_t.ppf(KILL_CONFIDENCE, max(1, int(n) - 1)))


def _same_quantity(recomputed: float, reported: float) -> None:
    if not math.isclose(recomputed, reported, rel_tol=_CORE_VALUE_REL_TOL, abs_tol=1e-6):
        raise _NoEvidence(f"reported value {reported:.6g} is not what the daily rows give ({recomputed:.6g})")


def _series(values: Any, *, min_days: int = 3) -> np.ndarray:
    array = np.asarray(list(values), dtype=np.float64)
    if array.size < min_days or not np.all(np.isfinite(array)):
        raise _NoEvidence(f"need >= {min_days} finite daily values, got {array.size}")
    return array


def serial_inflation(values: np.ndarray, lags: int) -> float:
    """Variance inflation of a mean from serial correlation; never below 1.

    Bartlett-weighted (Newey-West) sum of the first ``lags`` autocorrelations.
    Negative correlation would narrow an interval; that is not taken.
    """
    n = int(values.size)
    centered = values - float(values.mean())
    gamma0 = float(centered @ centered)
    if n < 3 or gamma0 <= 0.0:
        return 1.0
    total = 1.0
    max_lag = min(int(lags), n - 1)
    for lag in range(1, max_lag + 1):
        weight = 1.0 - lag / (max_lag + 1.0)
        total += 2.0 * weight * float(centered[lag:] @ centered[:-lag]) / gamma0
    return max(1.0, total)


def mean_standard_error(values: np.ndarray, lags: int) -> float:
    """Standard error of the mean of a daily series, widened for serial correlation."""
    n = int(values.size)
    sample_var = float(values.var(ddof=1))
    return math.sqrt(sample_var * serial_inflation(values, lags) / n)


def _upper_mean(values: np.ndarray, lags: int) -> tuple[float, float]:
    se = mean_standard_error(values, lags)
    return float(values.mean()) + _t(values.size) * se, se


def _sharpe_upper_annual(daily: np.ndarray, lags: int) -> tuple[float, float, float]:
    """Upper bound, standard error and point value of the annualized daily Sharpe (Mertens)."""
    std = float(daily.std(ddof=1))
    if std <= 0.0:
        raise _NoEvidence("daily pnl has no variance")
    sharpe = float(daily.mean()) / std
    skewness, kurtosis = sample_skew_kurtosis(daily)
    variance_term = max(1e-12, 1.0 - skewness * sharpe + ((kurtosis - 1.0) / 4.0) * sharpe**2)
    se = math.sqrt(variance_term * serial_inflation(daily, lags) / (daily.size - 1))
    scale = math.sqrt(_TRADING_DAYS_PER_YEAR)
    return (sharpe + _t(daily.size) * se) * scale, se * scale, sharpe * scale


def _wilson_bound(successes: float, n: float, *, upper: bool) -> float:
    if n <= 0:
        raise _NoEvidence("no observations for a proportion")
    p = successes / n
    z2 = _Z * _Z
    centre = (p + z2 / (2.0 * n)) / (1.0 + z2 / n)
    half = _Z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n)) / (1.0 + z2 / n)
    return centre + half if upper else centre - half


def _ratio_upper(numerators: np.ndarray, denominators: np.ndarray, lags: int) -> tuple[float, float, float]:
    """Upper bound of sum(num)/sum(den) over days, by day-clustered linearization."""
    total_den = float(denominators.sum())
    if total_den <= 0.0:
        raise _NoEvidence("ratio has no denominator")
    ratio = float(numerators.sum()) / total_den
    residuals = numerators - ratio * denominators
    se = mean_standard_error(residuals, lags) / (total_den / denominators.size)
    return ratio + _t(denominators.size) * se, ratio, se


def _day_rows(result: Any, key: str) -> tuple[np.ndarray, np.ndarray]:
    """Per-date (pnl_pts, ``key``) sums, in date order; undated rows are refused."""
    pnl: dict[str, float] = {}
    count: dict[str, float] = {}
    for row in getattr(result, "daily_pnl", None) or []:
        date = row.get("date") if isinstance(row, dict) else None
        if not isinstance(date, str) or not date:
            raise _NoEvidence("daily rows carry no date")
        pnl[date] = pnl.get(date, 0.0) + float(row.get("pnl_pts", 0.0) or 0.0)
        count[date] = count.get(date, 0.0) + float(row.get(key, 0) or 0)
    dates = sorted(pnl)
    return _series(pnl[d] for d in dates), _series(count[d] for d in dates)


# --- one evidence test per estimate gate ------------------------------------


def _sharpe_threshold(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    daily = _series(_to_daily_series(result.daily_pnl))
    upper, se, _ = _sharpe_upper_annual(daily, _lags(thresholds))
    threshold = _threshold(metrics, "threshold")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "standard_error": se}


def _deflated_sharpe_maker(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Powered when the Sharpe itself is shown to be below ``deflated_min``.

    The gate also subtracts a selection penalty, but that penalty shrinks as
    days are added: a candidate under ``deflated_min + penalty`` today may
    clear it later with the same Sharpe. Only the floor is a fixed target.
    """
    daily = _series(_to_daily_series(result.daily_pnl))
    upper, se, _ = _sharpe_upper_annual(daily, _lags(thresholds))
    threshold = _threshold(metrics, "deflated_min")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "standard_error": se}


def _winning_upper_pct(daily: np.ndarray, lags: int) -> tuple[float, float, float]:
    wins = (daily > 0).astype(np.float64)
    effective_n = daily.size / serial_inflation(wins, lags)
    share = float(wins.mean())
    return _wilson_bound(share * effective_n, effective_n, upper=True) * 100.0, effective_n, share * 100.0


def _winning_day_pct(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    daily = _series(_to_daily_series(result.daily_pnl))
    upper, effective_n, _ = _winning_upper_pct(daily, _lags(thresholds))
    threshold = _threshold(metrics, "threshold")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "effective_days": effective_n}


def _edge_per_round_trip(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    pnl, trips = _day_rows(result, "trips")
    upper, ratio, se = _ratio_upper(pnl, trips, _lags(thresholds))
    threshold = _threshold(metrics, "threshold_pts")
    return {
        "powered": upper < threshold,
        "upper_bound": upper,
        "threshold": threshold,
        "estimate": ratio,
        "standard_error": se,
    }


def _mean_daily_lower_bound_gate(
    series_of: Callable[[Any], list[float]], threshold_key: str
) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]:
    """Gates that pass when a lower bound of mean daily PnL clears a floor."""

    def test(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
        daily = _series(series_of(result.daily_pnl))
        upper, se = _upper_mean(daily, _lags(thresholds))
        threshold = _threshold(metrics, threshold_key)
        return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "standard_error": se}

    return test


def _fill_quality(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Powered only through the pnl-per-fill leg.

    The adverse-fill share is reported as one number for the whole run. Its
    spread across days is unknown, and one heavy day can carry it, so that leg
    blocks a PASS and never kills.
    """
    pnl, fills = _day_rows(result, "fills")
    min_ppf = _threshold(metrics, "min_pnl_per_fill")
    reported_ppf = _threshold(metrics, "pnl_per_fill")
    if reported_ppf >= min_ppf:
        return {"powered": False}
    upper, ratio, se = _ratio_upper(pnl, fills, _lags(thresholds))
    if not math.isclose(ratio, reported_ppf, rel_tol=1e-6, abs_tol=1e-9):
        raise _NoEvidence("pnl_per_fill does not match the daily rows")
    return {"powered": upper < min_ppf, "upper_bound": upper, "threshold": min_ppf, "standard_error": se}


# --- Gate C's own maker checks: same quantities, same tests -----------------


def _core_sharpe(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    daily = _series(_to_daily_series(result.daily_pnl))
    upper, se, point = _sharpe_upper_annual(daily, _lags(thresholds))
    _same_quantity(point, _threshold(metrics, "value"))
    threshold = _threshold(metrics, "threshold")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "standard_error": se}


def _core_winning_day_pct(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    daily = _series(_to_daily_series(result.daily_pnl))
    upper, effective_n, point = _winning_upper_pct(daily, _lags(thresholds))
    _same_quantity(point, _threshold(metrics, "value"))
    threshold = _threshold(metrics, "threshold")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "effective_days": effective_n}


def _core_pnl_per_fill(result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    pnl, fills = _day_rows(result, "fills")
    upper, ratio, se = _ratio_upper(pnl, fills, _lags(thresholds))
    _same_quantity(ratio, _threshold(metrics, "value"))
    threshold = _threshold(metrics, "threshold")
    return {"powered": upper < threshold, "upper_bound": upper, "threshold": threshold, "standard_error": se}


_ESTIMATE_TESTS: dict[str, Callable[[Any, Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]] = {
    "sharpe_threshold": _sharpe_threshold,
    "deflated_sharpe_maker": _deflated_sharpe_maker,
    "winning_day_pct": _winning_day_pct,
    "edge_per_round_trip": _edge_per_round_trip,
    "day_bootstrap_ci": _mean_daily_lower_bound_gate(_to_daily_series, "ci_min"),
    "stationary_block_bootstrap": _mean_daily_lower_bound_gate(_to_daily_series, "ci_min"),
    "cost_uncertainty": _mean_daily_lower_bound_gate(_to_traded_daily_series, "threshold_pts"),
    "fill_quality": _fill_quality,
    "gate_c.sharpe_is": _core_sharpe,
    "gate_c.winning_day_pct": _core_winning_day_pct,
    "gate_c.pnl_per_fill": _core_pnl_per_fill,
}

ESTIMATE_GATES = frozenset(_ESTIMATE_TESTS)


def assess_fail(
    name: str, result: Any, thresholds: Mapping[str, Any], metrics: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Evidence for one blocking FAIL, or ``None`` for a check not classified here.

    The returned dict always has ``powered`` (bool) and ``kind``. An estimate
    gate whose inputs are missing or degenerate, or whose test breaks, is not
    powered and says why in ``no_evidence``: a failure that cannot be measured
    cannot kill, and must not turn the measured FAIL into an ERROR either.
    """
    if name in ROBUSTNESS_GATES:
        return {"powered": False, "kind": ROBUSTNESS}
    test = _ESTIMATE_TESTS.get(name)
    if test is None:
        return None
    base: dict[str, Any] = {"kind": ESTIMATE, "confidence": KILL_CONFIDENCE}
    try:
        evidence = test(result, thresholds, metrics or {})
    except Exception as exc:  # noqa: BLE001 - recorded in the entry; see docstring
        return {**base, "powered": False, "no_evidence": str(exc) or type(exc).__name__}
    powered = bool(evidence.pop("powered"))
    return {**base, "powered": powered, **{k: float(v) for k, v in evidence.items()}}
