"""Combinatorial alpha operator library — pure-numpy signal primitives.

All operators follow a consistent contract:
  - Accept 1-D or broadcastable arrays; coerced internally via ``_as_1d``.
  - Accept an optional ``out`` buffer (pre-allocated, same shape) for zero-alloc reuse.
  - Return ``float64`` arrays of the same length as the (possibly truncated) input.
  - Never raise on empty inputs; return zero-filled arrays instead.

``OPERATORS`` at the bottom maps string names to callables for use by the expression
language and search engine.
"""

from __future__ import annotations

import os
from typing import Callable

import numpy as np

_NUMBA_ENABLED = os.getenv("HFT_RESEARCH_NUMBA", "1").strip().lower() in {"1", "true", "yes", "on"}
try:
    if _NUMBA_ENABLED:
        from numba import njit
    else:  # pragma: no cover - disabled path
        njit = None  # type: ignore[assignment]
except Exception:  # pragma: no cover - optional dependency
    njit = None  # type: ignore[assignment]
    _NUMBA_ENABLED = False

if njit is not None:

    @njit(cache=True, nogil=True)
    def _ts_total_numba_kernel(csum: np.ndarray, w: int, mean: bool, target: np.ndarray) -> None:
        """Rolling totals from numpy's running sum; numba's own starts from 0.0 and so loses a leading -0.0."""
        head = min(w, csum.size)
        for i in range(head):
            target[i] = csum[i] / (i + 1) if mean else csum[i] - 0.0
        if mean:
            for i in range(head, csum.size):
                target[i] = (csum[i] - csum[i - w]) / w
        else:
            for i in range(head, csum.size):
                target[i] = csum[i] - csum[i - w]

    @njit(cache=True, nogil=True)
    def _ts_rank_numba_kernel(arr: np.ndarray, w: int, target: np.ndarray) -> None:
        for i in range(arr.size):
            start = max(0, i - w + 1)
            last = arr[i]
            at_or_below = 0
            for j in range(start, i + 1):
                at_or_below += arr[j] <= last
            target[i] = at_or_below / (i - start + 1)

    @njit(cache=True, nogil=True)
    def _ts_std_numba_kernel(arr: np.ndarray, w: int, target: np.ndarray) -> None:
        n = arr.size
        if n == 0:
            return
        csum = np.cumsum(arr)
        csum2 = np.cumsum(arr * arr)
        for i in range(n):
            start = i - w + 1
            if start < 0:
                start = 0
            count = i - start + 1
            total = csum[i] - (csum[start - 1] if start > 0 else 0.0)
            total2 = csum2[i] - (csum2[start - 1] if start > 0 else 0.0)
            mean = total / count
            var = (total2 / count) - (mean * mean)
            target[i] = np.sqrt(var) if var > 0.0 else 0.0

    @njit(cache=True, nogil=True)
    def _ts_corr_numba_kernel(lhs: np.ndarray, rhs: np.ndarray, w: int, target: np.ndarray) -> None:
        n = lhs.size
        if n == 0:
            return
        csum_x = np.cumsum(lhs)
        csum_y = np.cumsum(rhs)
        csum_x2 = np.cumsum(lhs * lhs)
        csum_y2 = np.cumsum(rhs * rhs)
        csum_xy = np.cumsum(lhs * rhs)
        for i in range(n):
            start = i - w + 1
            if start < 0:
                start = 0
            count = i - start + 1
            if count < 2:
                target[i] = 0.0
                continue
            sx = csum_x[i] - (csum_x[start - 1] if start > 0 else 0.0)
            sy = csum_y[i] - (csum_y[start - 1] if start > 0 else 0.0)
            sx2 = csum_x2[i] - (csum_x2[start - 1] if start > 0 else 0.0)
            sy2 = csum_y2[i] - (csum_y2[start - 1] if start > 0 else 0.0)
            sxy = csum_xy[i] - (csum_xy[start - 1] if start > 0 else 0.0)
            cov_num = sxy - ((sx * sy) / count)
            var_x_num = sx2 - ((sx * sx) / count)
            var_y_num = sy2 - ((sy * sy) / count)
            if var_x_num <= 0.0 or var_y_num <= 0.0:
                target[i] = 0.0
                continue
            denom = np.sqrt(var_x_num * var_y_num)
            if denom <= 1e-24:
                target[i] = 0.0
                continue
            target[i] = cov_num / denom

    @njit(cache=True, nogil=True)
    def _zscore_roll_numba_kernel(arr: np.ndarray, w: int, target: np.ndarray) -> None:
        n = arr.size
        if n == 0:
            return
        csum = np.cumsum(arr)
        csum2 = np.cumsum(arr * arr)
        for i in range(n):
            start = i - w + 1
            if start < 0:
                start = 0
            count = i - start + 1
            total = csum[i] - (csum[start - 1] if start > 0 else 0.0)
            total2 = csum2[i] - (csum2[start - 1] if start > 0 else 0.0)
            mean = total / count
            var = (total2 / count) - (mean * mean)
            if var <= 0.0:
                target[i] = 0.0
            else:
                sigma = np.sqrt(var)
                target[i] = 0.0 if sigma <= 1e-12 else (arr[i] - mean) / sigma
else:  # pragma: no cover - no numba available
    _ts_total_numba_kernel = None
    _ts_rank_numba_kernel = None
    _ts_std_numba_kernel = None
    _ts_corr_numba_kernel = None
    _zscore_roll_numba_kernel = None


def ts_mean(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Rolling mean over the last *window* samples (inclusive)."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    csum = np.cumsum(arr, dtype=np.float64)
    if _NUMBA_ENABLED and _ts_total_numba_kernel is not None:
        _ts_total_numba_kernel(csum, w, True, target)
        return target
    for i in range(arr.size):
        start = max(0, i - w + 1)
        total = csum[i] - (csum[start - 1] if start > 0 else 0.0)
        target[i] = total / float(i - start + 1)
    return target


def ts_std(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Rolling standard deviation over the last *window* samples (inclusive)."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    if arr.size == 0:
        return target
    if _NUMBA_ENABLED and _ts_std_numba_kernel is not None:
        _ts_std_numba_kernel(arr, w, target)
        return target

    csum = np.cumsum(arr, dtype=np.float64)
    csum2 = np.cumsum(arr * arr, dtype=np.float64)
    for i in range(arr.size):
        start = max(0, i - w + 1)
        count = i - start + 1
        total = csum[i] - (csum[start - 1] if start > 0 else 0.0)
        total2 = csum2[i] - (csum2[start - 1] if start > 0 else 0.0)
        mean = total / float(count)
        var = (total2 / float(count)) - (mean * mean)
        target[i] = np.sqrt(var) if var > 0.0 else 0.0
    return target


def ts_sum(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Rolling sum over the last *window* samples (inclusive)."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    csum = np.cumsum(arr, dtype=np.float64)
    if _NUMBA_ENABLED and _ts_total_numba_kernel is not None:
        _ts_total_numba_kernel(csum, w, False, target)
        return target
    for i in range(arr.size):
        start = max(0, i - w + 1)
        target[i] = csum[i] - (csum[start - 1] if start > 0 else 0.0)
    return target


def ts_delta(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Difference between current value and the value *window* samples ago."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    target.fill(0.0)
    if arr.size > w:
        target[w:] = arr[w:] - arr[:-w]
    return target


def ts_rank(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Percentile rank of the current value within the last *window* samples."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    if _NUMBA_ENABLED and _ts_rank_numba_kernel is not None:
        _ts_rank_numba_kernel(arr, w, target)
        return target
    for i in range(arr.size):
        start = max(0, i - w + 1)
        view = arr[start : i + 1]
        rank = float(np.sum(view <= view[-1]))
        target[i] = rank / float(view.size)
    return target


def decay_linear(x: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Linearly-weighted moving average; weights increase linearly toward the current bar."""
    arr = _as_1d(x)
    w = max(1, int(window))
    target = _target(out, arr.shape)
    for i in range(arr.size):
        start = max(0, i - w + 1)
        view = arr[start : i + 1]
        weights = np.arange(1, view.size + 1, dtype=np.float64)
        target[i] = float(np.dot(view, weights) / np.sum(weights))
    return target


def ts_corr(x: np.ndarray, y: np.ndarray, window: int, *, out: np.ndarray | None = None) -> np.ndarray:
    """Rolling Pearson correlation between *x* and *y* over the last *window* samples."""
    lhs = _as_1d(x)
    rhs = _as_1d(y)
    n = min(lhs.size, rhs.size)
    lhs = lhs[:n]
    rhs = rhs[:n]
    w = max(2, int(window))
    target = _target(out, lhs.shape)
    if n == 0:
        return target
    if _NUMBA_ENABLED and _ts_corr_numba_kernel is not None:
        _ts_corr_numba_kernel(lhs, rhs, w, target)
        if target.size > n:
            target[n:] = 0.0
        return target

    csum_x = np.cumsum(lhs, dtype=np.float64)
    csum_y = np.cumsum(rhs, dtype=np.float64)
    csum_x2 = np.cumsum(lhs * lhs, dtype=np.float64)
    csum_y2 = np.cumsum(rhs * rhs, dtype=np.float64)
    csum_xy = np.cumsum(lhs * rhs, dtype=np.float64)

    for i in range(n):
        start = max(0, i - w + 1)
        count = i - start + 1
        if count < 2:
            target[i] = 0.0
            continue
        sx = csum_x[i] - (csum_x[start - 1] if start > 0 else 0.0)
        sy = csum_y[i] - (csum_y[start - 1] if start > 0 else 0.0)
        sx2 = csum_x2[i] - (csum_x2[start - 1] if start > 0 else 0.0)
        sy2 = csum_y2[i] - (csum_y2[start - 1] if start > 0 else 0.0)
        sxy = csum_xy[i] - (csum_xy[start - 1] if start > 0 else 0.0)

        count_f = float(count)
        cov_num = sxy - ((sx * sy) / count_f)
        var_x_num = sx2 - ((sx * sx) / count_f)
        var_y_num = sy2 - ((sy * sy) / count_f)
        if var_x_num <= 0.0 or var_y_num <= 0.0:
            target[i] = 0.0
            continue
        denom = np.sqrt(var_x_num * var_y_num)
        if denom <= 1e-24:
            target[i] = 0.0
            continue
        corr = cov_num / denom
        target[i] = float(corr) if np.isfinite(corr) else 0.0
    if target.size > n:
        target[n:] = 0.0
    return target


def rank(x: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Cross-sectional rank normalised to [0, 1] (0 = smallest, 1 = largest)."""
    arr = _as_1d(x)
    target = _target(out, arr.shape)
    if arr.size <= 1:
        target.fill(0.0)
        return target
    order = np.argsort(arr, kind="mergesort")
    target[order] = np.arange(arr.size, dtype=np.float64)
    target /= float(arr.size - 1)
    return target


def zscore(x: np.ndarray, window: int | None = None, *, out: np.ndarray | None = None) -> np.ndarray:
    """Z-score normalisation; rolling (over *window* bars) or full-series when *window* is None."""
    arr = _as_1d(x)
    target = _target(out, arr.shape)
    if window is None:
        mu = float(np.mean(arr))
        sigma = float(np.std(arr))
        if sigma <= 1e-12:
            target.fill(0.0)
            return target
        target[:] = (arr - mu) / sigma
        return target

    w = max(2, int(window))
    if arr.size == 0:
        return target
    if _NUMBA_ENABLED and _zscore_roll_numba_kernel is not None:
        _zscore_roll_numba_kernel(arr, w, target)
        return target

    csum = np.cumsum(arr, dtype=np.float64)
    csum2 = np.cumsum(arr * arr, dtype=np.float64)
    for i in range(arr.size):
        start = max(0, i - w + 1)
        count = i - start + 1
        total = csum[i] - (csum[start - 1] if start > 0 else 0.0)
        total2 = csum2[i] - (csum2[start - 1] if start > 0 else 0.0)
        mean = total / float(count)
        var = (total2 / float(count)) - (mean * mean)
        sigma = np.sqrt(var) if var > 0.0 else 0.0
        target[i] = 0.0 if sigma <= 1e-12 else (arr[i] - mean) / sigma
    return target


def sign(x: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Element-wise sign: −1, 0, or +1."""
    arr = _as_1d(x)
    target = _target(out, arr.shape)
    np.sign(arr, out=target)
    return target


def log1p(x: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Element-wise log(1 + x); values clipped to [−0.999999, ∞) to avoid log(0)."""
    arr = _as_1d(x)
    target = _target(out, arr.shape)
    np.log1p(np.clip(arr, a_min=-0.999999, a_max=None), out=target)
    return target


def abs_(x: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Element-wise absolute value."""
    arr = _as_1d(x)
    target = _target(out, arr.shape)
    np.abs(arr, out=target)
    return target


def add(x: np.ndarray, y: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Element-wise addition; arrays are aligned to the shorter length."""
    lhs, rhs = _align_2(x, y)
    target = _target(out, lhs.shape)
    np.add(lhs, rhs, out=target)
    return target


def mul(x: np.ndarray, y: np.ndarray, *, out: np.ndarray | None = None) -> np.ndarray:
    """Element-wise multiplication; arrays are aligned to the shorter length."""
    lhs, rhs = _align_2(x, y)
    target = _target(out, lhs.shape)
    np.multiply(lhs, rhs, out=target)
    return target


def div(x: np.ndarray, y: np.ndarray, *, out: np.ndarray | None = None, eps: float = 1e-12) -> np.ndarray:
    """Safe element-wise division; outputs 0 where |y| ≤ *eps* to avoid division by zero."""
    lhs, rhs = _align_2(x, y)
    target = _target(out, lhs.shape)
    np.divide(lhs, rhs, out=target, where=np.abs(rhs) > eps)
    target[np.abs(rhs) <= eps] = 0.0
    return target


def _target(out: np.ndarray | None, shape: tuple[int, ...]) -> np.ndarray:
    if out is None:
        return np.zeros(shape, dtype=np.float64)
    if out.shape != shape:
        raise ValueError(f"out shape mismatch: expected {shape}, got {out.shape}")
    return out


def _as_1d(x: np.ndarray) -> np.ndarray:
    return np.asarray(x, dtype=np.float64).reshape(-1)


def _align_2(x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    lhs = _as_1d(x)
    rhs = _as_1d(y)
    n = min(lhs.size, rhs.size)
    return lhs[:n], rhs[:n]


OPERATORS: dict[str, Callable[..., np.ndarray]] = {
    "abs": abs_,
    "add": add,
    "decay_linear": decay_linear,
    "div": div,
    "log1p": log1p,
    "mul": mul,
    "rank": rank,
    "sign": sign,
    "ts_corr": ts_corr,
    "ts_delta": ts_delta,
    "ts_mean": ts_mean,
    "ts_rank": ts_rank,
    "ts_std": ts_std,
    "ts_sum": ts_sum,
    "zscore": zscore,
}

# Operators whose output at index i depends only on the inputs at index i.
# These are the only ones safe to evaluate over a whole array that spans several
# reset segments (contracts, sessions).
ELEMENTWISE_OPERATORS: frozenset[str] = frozenset(
    {
        "abs",
        "add",
        "div",
        "log1p",
        "mul",
        "sign",
    }
)

# Everything else reads other positions: a rolling window (the ts_* family,
# decay_linear, windowed zscore) or the entire series (rank, window-less
# zscore). Evaluating any of these across a reset boundary lets samples from the
# previous contract or session into the current one's value, so expression
# evaluation must segment them. Derived rather than listed so that a new entry
# in OPERATORS is treated as cross-sample until someone proves otherwise.
CROSS_SAMPLE_OPERATORS: frozenset[str] = frozenset(OPERATORS) - ELEMENTWISE_OPERATORS
