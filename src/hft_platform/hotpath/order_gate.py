"""Unwired single-owner integer-key idempotency primitive.

The caller must supply stable, unique positive integer IDs. Probing is bounded
and fails closed; this is not a replacement for string-key gateway persistence.
"""

from numba import njit

from hft_platform.hotpath.kernel import write_cmd
from hft_platform.hotpath.layout import OP_NEW
from hft_platform.hotpath.ring import HEAD, TAIL

RESERVED = 0
DUPLICATE = 1
CAPACITY = 2
INVALID_KEY = 3
MAX_PROBES = 128


@njit(cache=True, nogil=True, inline="always")
def check_or_reserve(keys, key):
    if key <= 0:
        return INVALID_KEY
    if keys.size == 0:
        return CAPACITY
    index = key % keys.size
    for _ in range(min(keys.size, MAX_PROBES)):
        old = keys[index]
        if old == key:
            return DUPLICATE
        if old == 0:
            keys[index] = key
            return RESERVED
        index += 1
        if index == keys.size:
            index = 0
    return CAPACITY


@njit(cache=True, nogil=True, inline="always")
def dispatch_new(keys, key, halted, risk_approved, price, qty, exposure, limit, cmds, cursors, globals_):
    """Prototype NEW-only gate; caller supplies risk decision and integer identity.

    This is an offline primitive, not a substitute for GatewayService, broker
    dispatch, recovery, or the production exposure and policy implementations.
    A single owner must serialize access to all arrays.
    """
    if halted or not risk_approved or price <= 0 or qty <= 0 or exposure[0] < 0 or limit <= 0:
        return 0

    if exposure[0] > limit or qty > (limit - exposure[0]) // price:
        return 0
    mask = cmds.shape[0] - 1
    if cmds.shape[0] == 0 or cmds.shape[0] & mask or cursors[HEAD] - cursors[TAIL] > mask:
        return 0
    if check_or_reserve(keys, key) != RESERVED:
        return 0
    notional = price * qty
    exposure[0] += notional
    if not write_cmd(cmds, cursors, mask, globals_, OP_NEW, 0, 0, price, qty, key, key, 0, 0, 0, price, 0, 0, 0, 0):
        exposure[0] -= notional
        return 0
    return 1
