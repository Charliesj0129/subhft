"""Offline integer subset of execution callback normalization.

Inputs are already decoded; identifiers, account/strategy resolution, fee
calculation, callback parsing and event construction remain outside this kernel.
Both arrays must be int64. Output is [scaled price, quantity, side, match
timestamp]. No live wiring.
"""

from numba import njit


@njit(nogil=True)
def normalize_integer_fill(output, raw):
    """Normalize [price, quantity, side, timestamp, scale] without mutation on error."""
    if len(output) < 4 or len(raw) < 5:
        return False
    price, quantity, side, match_ts_ns, scale = raw[0], raw[1], raw[2], raw[3], raw[4]
    if (
        price < 0
        or quantity <= 0
        or (side != 0 and side != 1)
        or match_ts_ns <= 100_000_000_000_000_000
        or scale <= 0
        or price > 9_223_372_036_854_775_807 // scale
    ):
        return False
    output[0] = price * scale
    output[1] = quantity
    output[2] = side
    output[3] = match_ts_ns
    return True
