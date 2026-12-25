"""Compiled market-data normalization: raw quote fields to scaled integers.

Parity contract: feed_adapter/normalizer.py _scale_book_levels (round(price * scale) half to even, levels without a
positive price dropped, at most five priced levels, quantities 0 to int64 max), timebase.coerce_ns for integer stamps
and _validate_and_sync_timestamp. Anything the Python path would reject, log or correct (a non-finite price, a negative
quantity, a stamp too far in the future) returns a status other than NORM_OK and the caller runs the Python path on the
same payload, so refusal, logging and metrics stay in one place.

A raw row is one int64 row whose price words hold float64 bits:
[kind, symbol, n_bid, n_ask, stamp, local_ns, last_qty, 0, bid px, bid qty, ask px, ask qty, last px].
"""

from __future__ import annotations

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import LEAF
from hft_platform.hotpath.layout import (
    EV_ASK_PX,
    EV_ASK_QTY,
    EV_BID_PX,
    EV_BID_QTY,
    EV_EXCH_TS,
    EV_KIND,
    EV_LAST_PX,
    EV_LAST_QTY,
    EV_LOCAL_TS,
    EV_N_ASK,
    EV_N_BID,
    EV_SYM,
    KIND_BIDASK,
    KIND_TICK,
    MAX_LEVELS,
)

NORM_OK = 0
NORM_REFUSED = 1

RAW_KIND = 0
RAW_SYM = 1
RAW_N_BID = 2
RAW_N_ASK = 3
RAW_TS = 4
RAW_LOCAL = 5
RAW_LAST_QTY = 6
RAW_BID_PX = 8
RAW_BID_QTY = RAW_BID_PX + MAX_LEVELS
RAW_ASK_PX = RAW_BID_QTY + MAX_LEVELS
RAW_ASK_QTY = RAW_ASK_PX + MAX_LEVELS
RAW_LAST_PX = RAW_ASK_QTY + MAX_LEVELS
RAW_WIDTH = 32

INT64_LIMIT = 9.223372036854775e18
ROUNDING = 6755399441055744.0
ROUNDING_BITS = int(np.float64(ROUNDING).view(np.int64))
FAST_LIMIT = 2251799813685248.0


@njit(**LEAF, inline="always")
def stamp_ns(ts):
    """timebase.coerce_ns for a non-negative integer: seconds, ms, us or ns by magnitude."""
    x = float(ts)
    if x < 1e11:
        return ts * 1_000_000_000
    if x < 1e14:
        return ts * 1_000_000
    if x < 1e17:
        return ts * 1_000
    return ts


@njit(**LEAF, inline="always")
def scale_price(price, scale):
    """(ok, scaled) with ok False for a price the Python path refuses; the caller has checked price > 0."""
    x = np.rint(price * scale)
    ok = 1.0 <= x < INT64_LIMIT
    return ok, int(x) if ok else 0


@njit(**LEAF)
def scale_side(raw, fraw, px0, qty0, n, scale, out, out_px, out_qty):
    """One side of the book into out; returns the priced level count, or -1 when the Python path must decide."""
    m = 0
    for k in range(n):
        price = fraw[px0 + k]
        if not np.isfinite(price):
            return -1
        if price > 0.0:
            ok, scaled = scale_price(price, scale)
            qty = raw[qty0 + k]
            if not ok or qty < 0:
                return -1
            out[out_px + m] = scaled
            out[out_qty + m] = qty
            m += 1
    for k in range(m, MAX_LEVELS):
        out[out_px + k] = 0
        out[out_qty + k] = 0
    return m


@njit(**LEAF, inline="always")
def scale_full_side(raw, fraw, px0, qty0, n, scale, out, fout, out_px, out_qty):
    """scale_side for the usual case, without branches per level; False when any level needs scale_side.

    Adding 1.5 * 2**52 to a value below 2**51 rounds it half to even into the low mantissa bits, so subtracting the
    constant's bit pattern leaves the integer. Levels from n on read as zero.
    """
    good = True
    for k in range(MAX_LEVELS):
        used = k < n
        x = (fraw[px0 + k] if used else 0.0) * scale
        qty = raw[qty0 + k] if used else 0
        good &= (not used) | ((x > 0.5) & (x < FAST_LIMIT))
        good &= qty >= 0
        fout[out_px + k] = x + ROUNDING
        out[out_qty + k] = qty
    for k in range(MAX_LEVELS):
        out[out_px + k] -= ROUNDING_BITS
    return good


@njit(**LEAF)
def normalize_row(raw, scales, max_future, max_lag, out):
    """Normalize one raw row into the event-ring layout (words EV_KIND to EV_LOCAL_TS).

    max_future and max_lag are the normalizer's clamp limits in ns, 0 for off. On NORM_REFUSED out is not valid.
    """
    kind = raw[RAW_KIND]
    sym = raw[RAW_SYM]
    ts = raw[RAW_TS]
    nb = raw[RAW_N_BID]
    na = raw[RAW_N_ASK]
    if sym < 0 or sym >= scales.shape[0] or ts < 0 or nb < 0 or na < 0 or nb > MAX_LEVELS or na > MAX_LEVELS:
        return NORM_REFUSED
    scale = float(scales[sym])
    fraw = raw.view(np.float64)
    if kind == KIND_BIDASK:
        fout = out.view(np.float64)
        if not scale_full_side(raw, fraw, RAW_BID_PX, RAW_BID_QTY, nb, scale, out, fout, EV_BID_PX, EV_BID_QTY):
            nb = scale_side(raw, fraw, RAW_BID_PX, RAW_BID_QTY, nb, scale, out, EV_BID_PX, EV_BID_QTY)
        if not scale_full_side(raw, fraw, RAW_ASK_PX, RAW_ASK_QTY, na, scale, out, fout, EV_ASK_PX, EV_ASK_QTY):
            na = scale_side(raw, fraw, RAW_ASK_PX, RAW_ASK_QTY, na, scale, out, EV_ASK_PX, EV_ASK_QTY)
        if nb < 0 or na < 0:
            return NORM_REFUSED
        out[EV_LAST_PX] = 0
        out[EV_LAST_QTY] = 0
    elif kind == KIND_TICK:
        price = fraw[RAW_LAST_PX]
        qty = raw[RAW_LAST_QTY]
        if not price > 0.0 or qty < 0:
            return NORM_REFUSED
        ok, scaled = scale_price(price, scale)
        if not ok:
            return NORM_REFUSED
        for k in range(EV_BID_PX, EV_LAST_PX):
            out[k] = 0
        nb = 0
        na = 0
        out[EV_LAST_PX] = scaled
        out[EV_LAST_QTY] = qty
    else:
        return NORM_REFUSED
    ts = stamp_ns(ts)
    local = raw[RAW_LOCAL]
    if ts != 0:
        delta = local - ts
        if max_future != 0 and delta < -max_future:
            return NORM_REFUSED
        if delta < 0:
            local = ts
        elif max_lag != 0 and delta > max_lag:
            local = ts + max_lag
    out[EV_KIND] = kind
    out[EV_SYM] = sym
    out[EV_EXCH_TS] = ts
    out[EV_N_BID] = nb
    out[EV_N_ASK] = na
    out[EV_LOCAL_TS] = local
    return NORM_OK


@njit("i8(f8[::1], i8[::1], i8, f8, i8[:, ::1])", cache=True)
def scale_book(prices, volumes, n_bid, scale, out):
    """Both book sides at once: priced levels as [price, quantity] rows of out, bids first then asks from row 5.

    Returns bid levels * 8 + ask levels, or -1 when the Python path must decide.
    """
    n = prices.shape[0]
    if volumes.shape[0] != n or n_bid > n:
        return -1
    counts = [0, 0]
    for side in range(2):
        first = 0 if side == 0 else n_bid
        last = n_bid if side == 0 else n
        m = 0
        for k in range(first, last):
            price = prices[k]
            if not np.isfinite(price):
                return -1
            if price > 0.0:
                ok, scaled = scale_price(price, scale)
                if not ok or volumes[k] < 0 or m == MAX_LEVELS:
                    return -1
                out[side * MAX_LEVELS + m, 0] = scaled
                out[side * MAX_LEVELS + m, 1] = volumes[k]
                m += 1
        counts[side] = m
    return counts[0] * 8 + counts[1]
