"""Compiled port of FeatureEngine's per-symbol feature update (feature sets lob_shared_v1, v2 and v3).

Parity contract: feature/engine.py FeatureEngine._compute_values, on_tick and _compute_changed_mask give the same
integers, bit for bit. Float expressions keep the operand order of the Python source and are compiled without fast-math,
so every EMA goes through the same IEEE operations; round() is np.rint (half to even), as CPython's.

One symbol is one int64 row. The words below F_BASE are integers and the words from F_BASE on hold the float64
accumulators bit-cast, so a caller passes a single array. The last emitted values live in the row too, for the changed
mask.

Python integers have no width and int64 does. Inputs that could overflow (check_domain, and a mid-price jump or an
autocovariance too large for int64) return FEAT_DOMAIN before anything is written, and the caller continues in Python
from the exported state.
"""

from __future__ import annotations

import math

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import LEAF
from hft_platform.hotpath.layout import (
    BOOK_ASK_DEPTH,
    BOOK_BEST_ASK,
    BOOK_BEST_BID,
    BOOK_BID_DEPTH,
    BOOK_EXCH_TS,
    BOOK_MID_X2,
    BOOK_SPREAD,
    EV_ASK_QTY,
    EV_BID_QTY,
    EV_N_ASK,
    EV_N_BID,
    MAX_LEVELS,
    QUALITY_STATE_RESET,
)

FEAT_OK = 0
FEAT_DOMAIN = 1
FEAT_PARTIAL = 2
FEAT_NONE = 3
FEAT_NAN = 4

N_V1 = 16
N_V2 = 22
N_V3 = 27
RET_WINDOW = 40

I_INIT = 0
I_PREV_BID = 1
I_PREV_ASK = 2
I_PREV_BID_QTY = 3
I_PREV_ASK_QTY = 4
I_OFI_CUM = 5
I_RET_POS = 6
I_RET_COUNT = 7
I_AUTOCOV_SUM = 8
I_PREV_MID = 9
I_LAST_TOB = 10
I_ISS_PREV_MID = 11
I_ISS_COUNT = 12
I_MLDM_COUNT = 13
I_TOX_COUNT = 14
I_HAS_VALUES = 15
I_DEEP_BID = 16
I_DEEP_ASK = 20
I_WARM = 24
I_QUALITY_NEXT = 25
I_QUALITY = 26
I_CHANGED = 27
I_WARM_MASK = 28
I_VALUES = 32
I_RET_BUF = 64
F_BASE = 104

F_OFI_EMA8 = 0
F_SPREAD_EMA8 = 1
F_IMB_EMA8 = 2
F_ISS_OFI = 3
F_ISS_RET = 4
F_ISS_OFI2 = 5
F_ISS_OFI_RET = 6
F_ISS_BASE = 7
F_MLDM_FAST = 8
F_MLDM_SLOW = 9
F_MLDM_OUT = 10
F_TOX_SIGNED = 11
F_TOX_TOTAL = 12
F_AGG_OFI_5S = 13
F_AGG_OFI_30S = 14
F_AGG_IMB_5S = 15
F_AGG_SPREAD_30S = 16
F_AGG_SPREAD_300S = 17
F_WIDTH = 24
STATE_WIDTH = F_BASE + F_WIDTH

ALPHA_5S = 2.0 / 41.0
ALPHA_30S = 2.0 / 241.0
ALPHA_300S = 2.0 / 2401.0
ISS_ALPHA = 2.0 / 201.0
ISS_BASELINE_ALPHA = 2.0 / 2001.0
ISS_VAR_MIN = 0.01
ISS_THRESHOLD = 0.3
ISS_WARMUP = 400
ISS_CLIP = 1.0
MLDM_FAST = 0.11750309741540453
MLDM_SLOW = 0.015503876312911768
MLDM_OUT = 0.06058693718652422
MLDM_CLIP = 2.0
MLDM_WARMUP = 128
TOX_ALPHA = 0.04
TOX_WARMUP = 50

MAX_PRICE = 1 << 38
MAX_QTY = 1 << 24
MAX_DEPTH = 1 << 40
MAX_RETURN = 1 << 28
MAX_ROUNDED = 4.0e18
QUALITY_PARTIAL = 16
NO_VALUES = (0,) * N_V3


def new_state() -> np.ndarray:
    """One symbol's state row, equal to a fresh engine._LobKernelState."""
    state = np.zeros(STATE_WIDTH, dtype=np.int64)
    state[F_BASE:].view(np.float64)[F_ISS_OFI2] = 1.0
    return state


def new_states(n_symbols: int) -> np.ndarray:
    return np.tile(new_state(), (n_symbols, 1))


@njit(**LEAF, inline="always")
def round_int(x):
    return int(np.rint(x))


@njit(**LEAF)
def imbalance_ppm(bid, ask):
    total = bid + ask
    if total <= 0:
        return 0
    return round_int(((bid - ask) * 1_000_000.0) / float(total))


@njit(**LEAF)
def microprice_x2(best_bid, best_ask, bid_qty, ask_qty, mid_x2):
    total = bid_qty + ask_qty
    if total <= 0:
        return mid_x2
    return round_int((2.0 * ((best_ask * bid_qty) + (best_bid * ask_qty))) / float(total))


@njit(**LEAF)
def ofi_l1(st, best_bid, best_ask, bid_qty, ask_qty):
    prev_bid = st[I_PREV_BID]
    prev_ask = st[I_PREV_ASK]
    if best_bid > prev_bid:
        b_flow = bid_qty
    elif best_bid == prev_bid:
        b_flow = bid_qty - st[I_PREV_BID_QTY]
    else:
        b_flow = -st[I_PREV_BID_QTY]
    if best_ask > prev_ask:
        a_flow = -st[I_PREV_ASK_QTY]
    elif best_ask == prev_ask:
        a_flow = ask_qty - st[I_PREV_ASK_QTY]
    else:
        a_flow = ask_qty
    return b_flow - a_flow


@njit(**LEAF)
def ema8_update(fl, alpha, ofi_enabled, ofi_raw, spread, l1_ppm):
    keep = 1.0 - alpha
    fl[F_OFI_EMA8] = keep * fl[F_OFI_EMA8] + alpha * float(ofi_raw) if ofi_enabled else 0.0
    fl[F_SPREAD_EMA8] = keep * fl[F_SPREAD_EMA8] + alpha * float(spread)
    fl[F_IMB_EMA8] = keep * fl[F_IMB_EMA8] + alpha * float(l1_ppm)


@njit(**LEAF)
def ofi_depth_norm(fl, bid_qty, ask_qty):
    average = (bid_qty + ask_qty) // 2
    return round_int(fl[F_OFI_EMA8] * 1_000_000.0 / float(average)) if average > 0 else 0


@njit(**LEAF)
def ret_autocov(st, mid_x2):
    """Update the 40-return window and return (ok, value); ok is False, with nothing written, outside int64 range."""
    ret = mid_x2 - st[I_PREV_MID] if st[I_PREV_MID] != 0 else 0
    if ret >= MAX_RETURN or ret <= -MAX_RETURN:
        return False, 0
    pos = st[I_RET_POS]
    count = st[I_RET_COUNT]
    total = st[I_AUTOCOV_SUM]
    following = pos + 1 if pos + 1 < RET_WINDOW else 0
    if count == RET_WINDOW:
        total -= st[I_RET_BUF + pos] * st[I_RET_BUF + following]
    if count > 0:
        total += st[I_RET_BUF + (pos - 1 if pos > 0 else RET_WINDOW - 1)] * ret
    if count < RET_WINDOW:
        count += 1
    value = 0
    if count >= 3:
        x = float(total) * 1_000_000.0 / float(count - 1)
        if abs(x) > MAX_ROUNDED:
            return False, 0
        value = round_int(x)
    st[I_RET_BUF + pos] = ret
    st[I_AUTOCOV_SUM] = total
    st[I_RET_POS] = following
    st[I_RET_COUNT] = count
    st[I_PREV_MID] = mid_x2
    return True, value


@njit(**LEAF)
def tob_survival(st, ts, best_bid, best_ask):
    if best_bid != st[I_PREV_BID] or best_ask != st[I_PREV_ASK] or st[I_LAST_TOB] == 0:
        st[I_LAST_TOB] = ts
    if ts > 0 and st[I_LAST_TOB] > 0:
        return (ts - st[I_LAST_TOB]) // 1_000_000
    return 0


@njit(**LEAF)
def impact_surprise(st, fl, ofi_raw, mid_x2, bid_depth, ask_depth):
    depth_b_eq = 1.0 / (2.0 * float(max(bid_depth + ask_depth, 1)) + 1.0)
    st[I_ISS_COUNT] += 1
    if st[I_ISS_COUNT] <= 1:
        st[I_ISS_PREV_MID] = mid_x2
        fl[F_ISS_BASE] = depth_b_eq
        return 0
    ret = float(mid_x2 - st[I_ISS_PREV_MID])
    st[I_ISS_PREV_MID] = mid_x2
    ofi = float(ofi_raw)
    a = ISS_ALPHA
    ema_ofi = (1.0 - a) * fl[F_ISS_OFI] + a * ofi
    ema_ret = (1.0 - a) * fl[F_ISS_RET] + a * ret
    ema_ofi2 = (1.0 - a) * fl[F_ISS_OFI2] + a * ofi * ofi
    ema_ofi_ret = (1.0 - a) * fl[F_ISS_OFI_RET] + a * ofi * ret
    fl[F_ISS_OFI] = ema_ofi
    fl[F_ISS_RET] = ema_ret
    fl[F_ISS_OFI2] = ema_ofi2
    fl[F_ISS_OFI_RET] = ema_ofi_ret
    cov_hat = ema_ofi_ret - ema_ofi * ema_ret
    var_hat = ema_ofi2 - ema_ofi * ema_ofi
    b_hat = cov_hat / var_hat if var_hat > ISS_VAR_MIN else depth_b_eq
    ba = ISS_BASELINE_ALPHA
    base = (1.0 - ba) * fl[F_ISS_BASE] + ba * b_hat
    fl[F_ISS_BASE] = base
    b_eq = base if base > 1e-15 else depth_b_eq
    if st[I_ISS_COUNT] < ISS_WARMUP:
        return 0
    deviation = (b_hat - b_eq) / b_eq if b_eq > 1e-15 else 0.0
    if abs(deviation) < ISS_THRESHOLD:
        return 0
    raw = math.copysign(min(abs(deviation), ISS_CLIP), deviation)
    return round_int(max(-ISS_CLIP, min(ISS_CLIP, raw)) * 1000)


@njit(**LEAF)
def deep_momentum(st, fl, best_bid, best_ask, n_bid, n_ask, deep):
    """deep holds the level 2 to 5 quantities, four bids then four asks, 0 for an absent level."""
    net = 0
    for k in range(4):
        net += (deep[k] - st[I_DEEP_BID + k]) - (deep[4 + k] - st[I_DEEP_ASK + k])
        st[I_DEEP_BID + k] = deep[k]
        st[I_DEEP_ASK + k] = deep[4 + k]
    if best_bid != st[I_PREV_BID] or best_ask != st[I_PREV_ASK] or n_bid < 2 or n_ask < 2:
        net = 0
    x = float(net)
    fl[F_MLDM_FAST] += MLDM_FAST * (x - fl[F_MLDM_FAST])
    fl[F_MLDM_SLOW] += MLDM_SLOW * (x - fl[F_MLDM_SLOW])
    fl[F_MLDM_OUT] += MLDM_OUT * ((fl[F_MLDM_FAST] - fl[F_MLDM_SLOW]) - fl[F_MLDM_OUT])
    st[I_MLDM_COUNT] += 1
    if st[I_MLDM_COUNT] < MLDM_WARMUP:
        return 0
    return round_int(max(-MLDM_CLIP, min(MLDM_CLIP, fl[F_MLDM_OUT])) * 1000)


@njit(**LEAF)
def toxicity(st, fl):
    if st[I_TOX_COUNT] < TOX_WARMUP or fl[F_TOX_TOTAL] < 1.0:
        return 0
    return round_int(min(1.0, abs(fl[F_TOX_SIGNED]) / fl[F_TOX_TOTAL]) * 1000)


@njit(**LEAF)
def aggregate_emas(fl, ofi_raw, l1_ppm, spread):
    fl[F_AGG_OFI_5S] += ALPHA_5S * (float(ofi_raw) - fl[F_AGG_OFI_5S])
    fl[F_AGG_OFI_30S] += ALPHA_30S * (float(ofi_raw) - fl[F_AGG_OFI_30S])
    fl[F_AGG_IMB_5S] += ALPHA_5S * (float(l1_ppm) - fl[F_AGG_IMB_5S])
    fl[F_AGG_SPREAD_30S] += ALPHA_30S * (float(spread) - fl[F_AGG_SPREAD_30S])
    fl[F_AGG_SPREAD_300S] += ALPHA_300S * (float(spread) - fl[F_AGG_SPREAD_300S])


@njit(**LEAF, inline="always")
def outside(x, limit):
    return x < 0 or x >= limit


@njit(**LEAF)
def check_domain(best_bid, best_ask, mid_x2, spread, bid_depth, ask_depth, ts, bid_qty, ask_qty, deep):
    bad = outside(best_bid, MAX_PRICE) | outside(best_ask, MAX_PRICE) | outside(mid_x2, 2 * MAX_PRICE)
    bad |= outside(spread + MAX_PRICE, 2 * MAX_PRICE) | (ts < 0)
    bad |= outside(bid_depth, MAX_DEPTH) | outside(ask_depth, MAX_DEPTH)
    bad |= outside(bid_qty, MAX_QTY) | outside(ask_qty, MAX_QTY)
    for k in range(8):
        bad |= outside(deep[k], MAX_QTY)
    return not bad


@njit(**LEAF, inline="always")
def all_finite(fl):
    """_LobKernelState.has_nan, inverted: x * 0.0 is NaN for a NaN or an infinity and 0.0 for anything else."""
    acc = 0.0
    for k in range(F_WIDTH):
        acc += fl[k] * 0.0
    return acc == 0.0


@njit(**LEAF)
def feature_update(
    st, n, alpha, ofi_on, best_bid, best_ask, mid_x2, spread, bid_depth, ask_depth, ts, n_bid, n_ask, l1b, l1a, deep
):
    """Advance one symbol by one valid book; values go to st[I_VALUES:], the changed mask to st[I_CHANGED].

    n is the feature count of the set (N_V1, N_V2 or N_V3). Returns FEAT_OK, FEAT_DOMAIN with the row untouched, or
    FEAT_NAN when an accumulator is no longer finite: the caller must reset the symbol and emit nothing.
    """
    if not check_domain(best_bid, best_ask, mid_x2, spread, bid_depth, ask_depth, ts, l1b, l1a, deep):
        return FEAT_DOMAIN
    autocov = 0
    if n > N_V1:
        ok, autocov = ret_autocov(st, mid_x2)
        if not ok:
            return FEAT_DOMAIN
    fl = st[F_BASE:].view(np.float64)
    l1_ppm = imbalance_ppm(l1b, l1a)
    ofi_raw = 0
    if st[I_INIT] == 0:
        fl[F_SPREAD_EMA8] = float(spread)
        fl[F_IMB_EMA8] = float(l1_ppm)
        fl[F_AGG_OFI_5S] = 0.0
        fl[F_AGG_OFI_30S] = 0.0
        fl[F_AGG_IMB_5S] = float(l1_ppm)
        fl[F_AGG_SPREAD_30S] = float(spread)
        fl[F_AGG_SPREAD_300S] = float(spread)
        st[I_INIT] = 1
    else:
        if ofi_on:
            ofi_raw = ofi_l1(st, best_bid, best_ask, l1b, l1a)
            st[I_OFI_CUM] += ofi_raw
        else:
            st[I_OFI_CUM] = 0
        ema8_update(fl, alpha, ofi_on, ofi_raw, spread, l1_ppm)
    mask = 0
    known = st[I_HAS_VALUES] != 0
    out = st[I_VALUES : I_VALUES + N_V3]
    new = (
        best_bid,
        best_ask,
        mid_x2,
        spread,
        bid_depth,
        ask_depth,
        imbalance_ppm(bid_depth, ask_depth),
        microprice_x2(best_bid, best_ask, l1b, l1a, mid_x2),
        l1b,
        l1a,
        l1_ppm,
        ofi_raw,
        st[I_OFI_CUM],
        round_int(fl[F_OFI_EMA8]),
        round_int(fl[F_SPREAD_EMA8]),
        round_int(fl[F_IMB_EMA8]),
    )
    for k in range(N_V1):
        mask |= int(out[k] != new[k]) << k
        out[k] = new[k]
    if n > N_V1:
        extra = (
            ofi_depth_norm(fl, l1b, l1a),
            autocov,
            tob_survival(st, ts, best_bid, best_ask),
            impact_surprise(st, fl, ofi_raw, mid_x2, bid_depth, ask_depth),
            deep_momentum(st, fl, best_bid, best_ask, n_bid, n_ask, deep),
            toxicity(st, fl),
        )
        for k in range(N_V2 - N_V1):
            mask |= int(out[N_V1 + k] != extra[k]) << (N_V1 + k)
            out[N_V1 + k] = extra[k]
    if n > N_V2:
        aggregate_emas(fl, ofi_raw, l1_ppm, spread)
        for k in range(N_V3 - N_V2):
            v = round_int(fl[F_AGG_OFI_5S + k])
            mask |= int(out[N_V2 + k] != v) << (N_V2 + k)
            out[N_V2 + k] = v
    st[I_PREV_BID] = best_bid
    st[I_PREV_ASK] = best_ask
    st[I_PREV_BID_QTY] = l1b
    st[I_PREV_ASK_QTY] = l1a
    st[I_CHANGED] = mask if known else (1 << n) - 1
    st[I_HAS_VALUES] = 1
    return FEAT_OK if all_finite(fl) else FEAT_NAN


@njit(**LEAF)
def feature_tick(st, volume, direction, confidence):
    """FeatureEngine.on_tick for one classified trade."""
    if direction == 0 or volume <= 0:
        return
    fl = st[F_BASE:].view(np.float64)
    weight = max(0.0, min(1.0, float(confidence) / 1000.0))
    signed = float(direction * volume) * weight
    total = float(volume) * weight
    fl[F_TOX_SIGNED] += TOX_ALPHA * (signed - fl[F_TOX_SIGNED])
    fl[F_TOX_TOTAL] += TOX_ALPHA * (total - fl[F_TOX_TOTAL])
    st[I_TOX_COUNT] += 1


@njit(**LEAF)
def feature_reset(states, s, flag):
    """reset_symbol: a fresh row whose first update carries flag on top of what was already pending."""
    st = states[s]
    pending = st[I_QUALITY_NEXT] | flag
    st[:] = 0
    st[F_BASE:].view(np.float64)[F_ISS_OFI2] = 1.0
    st[I_QUALITY_NEXT] = pending


@njit(**LEAF)
def feature_process(states, books, ev, s, n, alpha, ofi_on, warmup):
    """The whole of process_lob_update for the event row ev, after lob_apply has updated books[s].

    A crossed, empty or one-sided book (mid 0) repeats the last values with the PARTIAL flag, or yields nothing before
    the first valid book. warmup holds the feature set's warmup_min_events. st[I_QUALITY_NEXT] is the pending GAP or
    RESET mask that an emitted update consumes. Returns FEAT_OK, FEAT_PARTIAL, FEAT_NONE or FEAT_DOMAIN.
    """
    st = states[s]
    b = books[s]
    status = FEAT_OK
    if b[BOOK_MID_X2] == 0:
        if st[I_WARM] == 0:
            return FEAT_NONE
        st[I_QUALITY] = st[I_QUALITY_NEXT] | QUALITY_PARTIAL
        st[I_CHANGED] = 0
        st[I_QUALITY_NEXT] = 0
        status = FEAT_PARTIAL
    else:
        nb = min(ev[EV_N_BID], MAX_LEVELS)
        na = min(ev[EV_N_ASK], MAX_LEVELS)
        deep = (
            ev[EV_BID_QTY + 1] if nb > 1 else 0,
            ev[EV_BID_QTY + 2] if nb > 2 else 0,
            ev[EV_BID_QTY + 3] if nb > 3 else 0,
            ev[EV_BID_QTY + 4] if nb > 4 else 0,
            ev[EV_ASK_QTY + 1] if na > 1 else 0,
            ev[EV_ASK_QTY + 2] if na > 2 else 0,
            ev[EV_ASK_QTY + 3] if na > 3 else 0,
            ev[EV_ASK_QTY + 4] if na > 4 else 0,
        )
        status = feature_update(
            st,
            n,
            alpha,
            ofi_on,
            b[BOOK_BEST_BID],
            b[BOOK_BEST_ASK],
            b[BOOK_MID_X2],
            b[BOOK_SPREAD],
            b[BOOK_BID_DEPTH],
            b[BOOK_ASK_DEPTH],
            b[BOOK_EXCH_TS],
            nb,
            na,
            ev[EV_BID_QTY] if nb > 0 else 0,
            ev[EV_ASK_QTY] if na > 0 else 0,
            deep,
        )
        if status == FEAT_NAN:
            feature_reset(states, s, QUALITY_STATE_RESET)
            return FEAT_NONE
        if status != FEAT_OK:
            return status
        st[I_WARM] += 1
        st[I_QUALITY] = st[I_QUALITY_NEXT]
        st[I_QUALITY_NEXT] = 0
    if st[I_WARM_MASK] != (1 << n) - 1:
        ready = 0
        for k in range(n):
            ready |= int(st[I_WARM] >= warmup[k]) << k
        st[I_WARM_MASK] = ready
    return status


@njit(
    "Tuple((i8, i8, UniTuple(i8, 27)))(i8[::1], i8, f8, b1, i8[:, ::1], i8[:, ::1], i8, i8, i8, i8, i8, i8, i8)",
    cache=True,
)
def service_step(st, n, alpha, ofi_on, bids, asks, best_bid, best_ask, mid_x2, spread, bid_depth, ask_depth, ts):
    """feature_update on (N, 2) int64 book sides, called from Python with the GIL held.

    Returns (status, changed mask, 27 values); the values past n are meaningless for the smaller sets. The signature is
    fixed: any other array type raises TypeError instead of compiling a new version while quotes wait.
    """
    if bids.shape[1] != 2 or asks.shape[1] != 2:
        return FEAT_DOMAIN, 0, NO_VALUES
    nb = min(bids.shape[0], MAX_LEVELS)
    na = min(asks.shape[0], MAX_LEVELS)
    deep = (
        bids[1, 1] if nb > 1 else 0,
        bids[2, 1] if nb > 2 else 0,
        bids[3, 1] if nb > 3 else 0,
        bids[4, 1] if nb > 4 else 0,
        asks[1, 1] if na > 1 else 0,
        asks[2, 1] if na > 2 else 0,
        asks[3, 1] if na > 3 else 0,
        asks[4, 1] if na > 4 else 0,
    )
    l1b = bids[0, 1] if nb > 0 else 0
    l1a = asks[0, 1] if na > 0 else 0
    status = feature_update(
        st, n, alpha, ofi_on, best_bid, best_ask, mid_x2, spread, bid_depth, ask_depth, ts, nb, na, l1b, l1a, deep
    )
    v = st[I_VALUES : I_VALUES + N_V3]
    return (
        status,
        st[I_CHANGED],
        (
            v[0],
            v[1],
            v[2],
            v[3],
            v[4],
            v[5],
            v[6],
            v[7],
            v[8],
            v[9],
            v[10],
            v[11],
            v[12],
            v[13],
            v[14],
            v[15],
            v[16],
            v[17],
            v[18],
            v[19],
            v[20],
            v[21],
            v[22],
            v[23],
            v[24],
            v[25],
            v[26],
        ),
    )
