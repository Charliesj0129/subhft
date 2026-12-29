"""Opt-in compiled backend of FeatureEngine (kernel_backend="numba" or HFT_FEATURE_ENGINE_BACKEND=numba).

One state row per symbol, driven by hotpath/features.py. The engine asks step() for the values of an update and keeps
every other rule (ordering, quality flags, warm-up, locking) in its own Python. When an update is outside the kernel's
domain (a book side that is not integer levels, or a number that could overflow int64), step() hands the symbol
back: the row is exported to the Python state object and that symbol stays on the Python path until it is reset.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from hft_platform.hotpath import features as k

FEATURE_SETS = {"lob_shared_v1": k.N_V1, "lob_shared_v2": k.N_V2, "lob_shared_v3": k.N_V3}
_EMPTY = np.zeros((0, 2), dtype=np.int64)
_INT_FIELDS = (
    ("prev_best_bid", k.I_PREV_BID),
    ("prev_best_ask", k.I_PREV_ASK),
    ("prev_l1_bid_qty", k.I_PREV_BID_QTY),
    ("prev_l1_ask_qty", k.I_PREV_ASK_QTY),
    ("ofi_l1_cum", k.I_OFI_CUM),
    ("ret_buf_pos", k.I_RET_POS),
    ("ret_buf_count", k.I_RET_COUNT),
    ("ret_autocov_sum", k.I_AUTOCOV_SUM),
    ("prev_mid_price_x2", k.I_PREV_MID),
    ("last_tob_change_ns", k.I_LAST_TOB),
    ("iss_prev_mid_x2", k.I_ISS_PREV_MID),
    ("iss_tick_count", k.I_ISS_COUNT),
    ("mldm_tick_count", k.I_MLDM_COUNT),
    ("tox_tick_count", k.I_TOX_COUNT),
)
_FLOAT_FIELDS = (
    ("ofi_l1_ema8", k.F_OFI_EMA8),
    ("spread_ema8", k.F_SPREAD_EMA8),
    ("imbalance_ema8_ppm", k.F_IMB_EMA8),
    ("iss_ema_ofi", k.F_ISS_OFI),
    ("iss_ema_ret", k.F_ISS_RET),
    ("iss_ema_ofi2", k.F_ISS_OFI2),
    ("iss_ema_ofi_ret", k.F_ISS_OFI_RET),
    ("iss_baseline_ema", k.F_ISS_BASE),
    ("mldm_deep_ema_fast", k.F_MLDM_FAST),
    ("mldm_deep_ema_slow", k.F_MLDM_SLOW),
    ("mldm_output_ema", k.F_MLDM_OUT),
    ("tox_signed_vol_ema", k.F_TOX_SIGNED),
    ("tox_total_vol_ema", k.F_TOX_TOTAL),
    ("agg_ofi_ema5s", k.F_AGG_OFI_5S),
    ("agg_ofi_ema30s", k.F_AGG_OFI_30S),
    ("agg_imb_ema5s", k.F_AGG_IMB_5S),
    ("agg_spread_ema30s", k.F_AGG_SPREAD_30S),
    ("agg_spread_ema300s", k.F_AGG_SPREAD_300S),
)


def export_state(row: np.ndarray, target: Any) -> Any:
    """Copy a state row into an engine._LobKernelState, exactly."""
    for name, i in _INT_FIELDS:
        setattr(target, name, int(row[i]))
    floats = row[k.F_BASE :].view(np.float64)
    for name, i in _FLOAT_FIELDS:
        setattr(target, name, float(floats[i]))
    target.initialized = bool(row[k.I_INIT])
    target.ret_buf = row[k.I_RET_BUF : k.I_RET_BUF + k.RET_WINDOW].tolist()
    for level in range(4):
        setattr(target, f"mldm_prev_bid_qty_l{level + 2}", float(row[k.I_DEEP_BID + level]))
        setattr(target, f"mldm_prev_ask_qty_l{level + 2}", float(row[k.I_DEEP_ASK + level]))
    return target


def _side(levels: Any) -> np.ndarray | None:
    """The side as an array for the kernel, or None when only the Python path knows how to read it.

    An ndarray goes through as it is: the kernel's fixed signature refuses anything but writable C-ordered int64.
    """
    if type(levels) is np.ndarray:
        return levels
    if type(levels) is not list:
        return None
    if not levels:
        return _EMPTY
    for level in levels:
        if type(level) not in (list, tuple) or len(level) != 2:
            return None
        if type(level[0]) is not int or type(level[1]) is not int or not 0 <= level[1] < k.MAX_QTY:
            return None
        if not 0 <= level[0] < k.MAX_PRICE:
            return None
    return np.array(levels, dtype=np.int64)


class CompiledFeatures:
    """State rows and kernel calls for one FeatureEngine."""

    __slots__ = ("rows", "_n", "_alpha", "_ofi_enabled")

    def __init__(self, n_features: int) -> None:
        self.rows: dict[str, np.ndarray] = {}
        self._n = n_features
        self._alpha = 2.0 / 9.0
        self._ofi_enabled = True
        self._warm()

    def _warm(self) -> None:
        """Compile or load the kernels now, never on the first quote."""
        row = k.new_state()
        k.service_step(row, self._n, self._alpha, True, _EMPTY, _EMPTY, 1, 2, 3, 1, 0, 0, 1)
        k.feature_tick(row, 1, 1, 1000)

    def configure(self, ema_alpha: float, ofi_enabled: bool) -> None:
        self._alpha = float(ema_alpha)
        self._ofi_enabled = bool(ofi_enabled)

    def step(self, row: np.ndarray, event: Any, stats: Any) -> tuple[tuple[int, ...], int, bool] | None:
        """(values, changed mask, state finite) for one update, or None when Python must take this symbol over."""
        if event is None:
            return None
        bids = _side(getattr(event, "bids", None))
        asks = _side(getattr(event, "asks", None))
        if bids is None or asks is None:
            return None
        try:
            status, changed, values = k.service_step(
                row,
                self._n,
                self._alpha,
                self._ofi_enabled,
                bids,
                asks,
                int(getattr(stats, "best_bid", 0) or 0),
                int(getattr(stats, "best_ask", 0) or 0),
                int(getattr(stats, "mid_price_x2", 0) or 0),
                int(getattr(stats, "spread_scaled", 0) or 0),
                int(getattr(stats, "bid_depth", 0) or 0),
                int(getattr(stats, "ask_depth", 0) or 0),
                int(getattr(stats, "ts", 0) or 0),
            )
        except (OverflowError, TypeError):
            return None
        if status == k.FEAT_DOMAIN:
            return None
        return (values if self._n == k.N_V3 else values[: self._n]), changed, status == k.FEAT_OK

    @staticmethod
    def tick(row: np.ndarray, volume: int, direction: int, confidence: int) -> bool:
        """Apply one classified trade; False when a value does not fit the kernel."""
        if type(volume) is not int or type(direction) is not int or type(confidence) is not int:
            return False
        if volume >= k.MAX_QTY or not -1 <= direction <= 1 or not -k.MAX_QTY < confidence < k.MAX_QTY:
            return False
        k.feature_tick(row, volume, direction, confidence)
        return True
