"""Compiled top-of-book state with the exact update rules of LOBEngine.

One int64 row per symbol (layout.BOOK_*) plus one float64 imbalance per
symbol. Parity contract with feed_adapter/lob_engine.py BookState:
apply_update (late packet kept out, zero timestamp keeps the old one,
full replace of both sides), _recompute (depth sums, crossed book reads as
invalid, top-1 imbalance) and update_tick.
"""

from __future__ import annotations

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import LEAF
from hft_platform.hotpath.layout import (
    BOOK_ASK_DEPTH,
    BOOK_ASK_PX,
    BOOK_ASK_QTY,
    BOOK_BEST_ASK,
    BOOK_BEST_BID,
    BOOK_BID_DEPTH,
    BOOK_BID_PX,
    BOOK_BID_QTY,
    BOOK_EXCH_TS,
    BOOK_LAST_PX,
    BOOK_LAST_QTY,
    BOOK_MID_X2,
    BOOK_N_ASK,
    BOOK_N_BID,
    BOOK_SPREAD,
    BOOK_VERSION,
    BOOK_WIDTH,
    EV_ASK_PX,
    EV_ASK_QTY,
    EV_BID_PX,
    EV_BID_QTY,
    EV_EXCH_TS,
    EV_KIND,
    EV_LAST_PX,
    EV_LAST_QTY,
    EV_N_ASK,
    EV_N_BID,
    EV_SYM,
    KIND_BIDASK,
    KIND_TICK,
)

STATS_NONE = 0
STATS_EMIT = 1


def new_books(n_symbols: int) -> tuple[np.ndarray, np.ndarray]:
    return np.zeros((n_symbols, BOOK_WIDTH), dtype=np.int64), np.zeros(n_symbols, dtype=np.float64)


@njit(**LEAF, inline="always")
def lob_apply(books, imbalance, ev) -> int:
    s = ev[EV_SYM]
    b = books[s]
    kind = ev[EV_KIND]
    ts = ev[EV_EXCH_TS]
    if kind == KIND_TICK:
        if ts > 0 and ts < b[BOOK_EXCH_TS]:
            return STATS_NONE
        b[BOOK_EXCH_TS] = ts
        b[BOOK_LAST_PX] = ev[EV_LAST_PX]
        b[BOOK_LAST_QTY] = ev[EV_LAST_QTY]
        return STATS_NONE
    if kind != KIND_BIDASK:
        return STATS_NONE
    if ts > 0 and ts < b[BOOK_EXCH_TS]:
        return STATS_EMIT
    if ts == 0 and b[BOOK_EXCH_TS] > 0:
        ts = b[BOOK_EXCH_TS]
    b[BOOK_EXCH_TS] = ts
    nb = ev[EV_N_BID]
    na = ev[EV_N_ASK]
    bid_depth = 0
    ask_depth = 0
    for k in range(nb):
        q = ev[EV_BID_QTY + k]
        b[BOOK_BID_PX + k] = ev[EV_BID_PX + k]
        b[BOOK_BID_QTY + k] = q
        bid_depth += q
    for k in range(na):
        q = ev[EV_ASK_QTY + k]
        b[BOOK_ASK_PX + k] = ev[EV_ASK_PX + k]
        b[BOOK_ASK_QTY + k] = q
        ask_depth += q
    b[BOOK_N_BID] = nb
    b[BOOK_N_ASK] = na
    b[BOOK_BID_DEPTH] = bid_depth
    b[BOOK_ASK_DEPTH] = ask_depth
    best_bid = ev[EV_BID_PX] if nb > 0 else 0
    best_ask = ev[EV_ASK_PX] if na > 0 else 0
    bid_top = ev[EV_BID_QTY] if nb > 0 else 0
    ask_top = ev[EV_ASK_QTY] if na > 0 else 0
    b[BOOK_BEST_BID] = best_bid
    b[BOOK_BEST_ASK] = best_ask
    if best_bid > 0 and best_ask > 0 and best_ask >= best_bid:
        b[BOOK_MID_X2] = best_bid + best_ask
        b[BOOK_SPREAD] = best_ask - best_bid
        total = bid_top + ask_top
        if total > 0:
            imbalance[s] = (bid_top - ask_top) / total
        else:
            imbalance[s] = 0.0
    else:
        b[BOOK_MID_X2] = 0
        b[BOOK_SPREAD] = 0
        imbalance[s] = 0.0
    b[BOOK_VERSION] += 1
    return STATS_EMIT


@njit(**LEAF)
def lob_apply_one(books, imbalance, ev) -> int:
    return lob_apply(books, imbalance, ev)
