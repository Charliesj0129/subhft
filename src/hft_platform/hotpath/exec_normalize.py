"""Compiled normalization of one execution (deal) report whose callback fields are already in a fixed-width row.

Parity contract: ExecutionNormalizer.normalize_fill with the Shioaji field map, no fee calculator and no injected
strategy: quantity, side, symbol, price scaling, timestamp units, account, the strategy and order key resolved from the
order-id map (exact id, the growing order-number prefix, the live-only rule for recycled ids) and the custom-field
fallback. Reading the fields out of the SDK's Python object, metrics, fee and the FillEvent stay with the caller.

FILL_SLOW means the Python path must decide: a value it would refuse, log, replace by the current time or resolve by
insertion order. Identifiers are 16 bytes, zero padded, in two words; pack_id refuses anything longer.
"""

from __future__ import annotations

import math

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import LEAF

FILL_OK = 0
FILL_SLOW = 1

SIDE_BUY = 0
SIDE_SELL = 1

IN_QTY = 0
IN_SIDE = 1
IN_PRICE = 2
IN_TS = 3
IN_TS_IS_INT = 4
IN_INGEST = 5
IN_SYMBOL = 6
IN_ORDER = 8
IN_SEQ = 10
IN_OTHER = 12
IN_CUSTOM = 14
IN_ACCOUNT = 16
IN_WIDTH = 18

OUT_SYMBOL = 0
OUT_SIDE = 1
OUT_QTY = 2
OUT_PRICE = 3
OUT_MATCH_TS = 4
OUT_INGEST = 5
OUT_STRATEGY = 6
OUT_ORDER_KEY = 7
OUT_ACCOUNT = 8
OUT_ORDER = 10
OUT_FILL = 12
OUT_WIDTH = 16
STRATEGY_FROM_CUSTOM = -1
STRATEGY_UNKNOWN = -2
NO_ORDER_KEY = -1

T_KEY = 0
T_USED = 2
T_A = 3
T_B = 4
T_LIVE = 5
T_WIDTH = 8

ID_BYTES = 16
MAX_EXACT = 9.0e15


def pack_id(text: str) -> tuple[int, int]:
    """The two words of an identifier; ValueError when it does not fit or could be changed by padding or stripping."""
    raw = text.encode("ascii")
    if not raw or len(raw) > ID_BYTES or min(raw) <= 32:
        raise ValueError("identifier does not fit a 16-byte word pair")
    words = np.frombuffer(raw.ljust(ID_BYTES, b"\0"), dtype=np.int64)
    return int(words[0]), int(words[1])


def new_table(capacity: int) -> np.ndarray:
    if capacity <= 0 or capacity & (capacity - 1):
        raise ValueError(f"table capacity must be a power of two, got {capacity}")
    return np.zeros((capacity, T_WIDTH), dtype=np.int64)


@njit(**LEAF, inline="always")
def _slot_of(w0, w1, mask):
    h = (w0 ^ (w1 * -7046029254386353131)) * -4658895280553007687
    return ((h ^ (h >> 29)) * -7723592293110705685 >> 17) & mask


@njit(**LEAF)
def table_find(table, w0, w1):
    """Row index of the key, or -1. The table is never full (table_put keeps a free row)."""
    mask = table.shape[0] - 1
    i = _slot_of(w0, w1, mask)
    while table[i, T_USED] != 0:
        if table[i, T_KEY] == w0 and table[i, T_KEY + 1] == w1:
            return i
        i = (i + 1) & mask
    return -1


@njit(**LEAF)
def table_put(table, w0, w1, a, b, live):
    """Insert or replace a key; False when the table would lose its last free row."""
    mask = table.shape[0] - 1
    i = _slot_of(w0, w1, mask)
    for _ in range(mask):
        if table[i, T_USED] == 0 or (table[i, T_KEY] == w0 and table[i, T_KEY + 1] == w1):
            if table[i, T_USED] == 0:
                used = 0
                for k in range(table.shape[0]):
                    used += table[k, T_USED]
                if used >= mask:
                    return False
            table[i, T_KEY] = w0
            table[i, T_KEY + 1] = w1
            table[i, T_A] = a
            table[i, T_B] = b
            table[i, T_LIVE] = live
            table[i, T_USED] = 1
            return True
        i = (i + 1) & mask
    return False


@njit(**LEAF)
def resolve_id(table, w0, w1, live_only):
    """OrderIdResolver.resolve_order_key_candidate: row index, -1 for no match, -2 when two prefixes compete."""
    if w0 == 0:
        return -1
    i = table_find(table, w0, w1)
    if i >= 0 and (not live_only or table[i, T_LIVE] != 0):
        return i
    found = -1
    while w0 != 0:
        if w1 != 0:
            w1 = _drop_last_byte(w1)
        else:
            w0 = _drop_last_byte(w0)
            if w0 == 0:
                break
        i = table_find(table, w0, w1)
        if i >= 0 and (not live_only or table[i, T_LIVE] != 0):
            if found >= 0:
                return -2
            found = i
    return found


@njit(**LEAF, inline="always")
def _drop_last_byte(w):
    """Clear the highest non-zero byte of a little-endian word."""
    keep = np.uint64(0xFFFFFFFFFFFFFFFF)
    u = np.uint64(w)
    while u & keep == u:
        keep = keep >> np.uint64(8)
    return np.int64(u & keep)


@njit(**LEAF, inline="always")
def scale_exact(price, scale):
    """(ok, int(Decimal(str(price)) * scale)).

    When the nearest integer n satisfies n / scale == price, the shortest decimal of price is n / scale. Otherwise the
    product is truncated, unless it is so close to an integer that only the decimal expansion can tell.
    """
    x = price * scale
    if not 0.0 <= x < MAX_EXACT:
        return False, 0
    n = np.rint(x)
    if n / scale == price:
        return True, int(n)
    if abs(x - n) <= 1e-6 + x * 1e-15:
        return False, 0
    return True, int(math.floor(x))


@njit(**LEAF, inline="always")
def match_ns(word, value, is_int):
    """ExecutionNormalizer._normalize_ts_ns for a present stamp; -1 when Python must decide."""
    if is_int != 0:
        if word > 100_000_000_000_000_000:
            return word
        value = float(word)
    if not 0.0 < value < 9.2e18:
        return -1
    if value > 1e17:
        return int(value)
    if value > 1e14:
        return int(value * 1_000)
    if value > 1e11:
        return int(value * 1_000_000)
    if value > 9.2e9:
        return -1
    return int(value * 1_000_000_000)


@njit(**LEAF)
def normalize_fill_row(row, symbols, orders, out):
    """Normalize one decoded report; symbols: code to (symbol id, scale), orders: id to (order key, strategy)."""
    qty = row[IN_QTY]
    side = row[IN_SIDE]
    if qty <= 0 or (side != SIDE_BUY and side != SIDE_SELL) or row[IN_ACCOUNT] == 0 or row[IN_SEQ] == 0:
        return FILL_SLOW
    sym = table_find(symbols, row[IN_SYMBOL], row[IN_SYMBOL + 1])
    if sym < 0:
        return FILL_SLOW
    real = row.view(np.float64)
    ok, price = scale_exact(real[IN_PRICE], float(symbols[sym, T_B]))
    ts = match_ns(row[IN_TS], real[IN_TS], row[IN_TS_IS_INT])
    if not ok or ts < 0:
        return FILL_SLOW
    strategy = resolve_id(orders, row[IN_ORDER], row[IN_ORDER + 1], False)
    key = strategy
    if strategy == -1:
        seq = resolve_id(orders, row[IN_SEQ], row[IN_SEQ + 1], True)
        key = resolve_id(orders, row[IN_OTHER], row[IN_OTHER + 1], True)
        if key == -1:
            key = resolve_id(orders, row[IN_CUSTOM], row[IN_CUSTOM + 1], True)
        strategy = seq if seq != -1 else key
    if strategy == -2 or key == -2:
        return FILL_SLOW
    if strategy >= 0:
        out[OUT_STRATEGY] = orders[strategy, T_B]
    else:
        out[OUT_STRATEGY] = STRATEGY_FROM_CUSTOM if row[IN_CUSTOM] != 0 else STRATEGY_UNKNOWN
    out[OUT_ORDER_KEY] = orders[key, T_A] if key >= 0 else NO_ORDER_KEY
    out[OUT_SYMBOL] = symbols[sym, T_A]
    out[OUT_SIDE] = side
    out[OUT_QTY] = qty
    out[OUT_PRICE] = price
    out[OUT_MATCH_TS] = ts
    out[OUT_INGEST] = row[IN_INGEST]
    for k in range(2):
        out[OUT_ACCOUNT + k] = row[IN_ACCOUNT + k]
        out[OUT_ORDER + k] = row[IN_ORDER + k]
        out[OUT_FILL + k] = row[IN_SEQ + k]
    return FILL_OK
