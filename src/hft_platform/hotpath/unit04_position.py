"""Bounded integer position-update kernel for offline unit-04 experiments.

State is a writable int64 array of length five: [net quantity, average price,
realized PnL, fees, match timestamp]. Inputs must fit signed int64 before entry.
Inputs outside the documented arithmetic domain are rejected without mutation.
This kernel is not wired to PositionStore or any production service.
"""

from numba import njit

MAX_QTY = 1_000_000
MAX_PRICE = 1_000_000_000
MAX_ACCUMULATED = 1_000_000_000_000_000
MAX_MULTIPLIER = 200


@njit(nogil=True)
def update_position(state, side, quantity, price, fee, match_ts_ns, multiplier):
    net, average, realized, fees = state[0], state[1], state[2], state[3]
    if (
        (side != 0 and side != 1)
        or quantity <= 0
        or quantity > MAX_QTY
        or net < -MAX_QTY
        or net > MAX_QTY
        or average < 0
        or average > MAX_PRICE
        or price < 0
        or price > MAX_PRICE
        or fee < 0
        or fee > MAX_ACCUMULATED
        or realized < -MAX_ACCUMULATED
        or realized > MAX_ACCUMULATED
        or fees < 0
        or fees > MAX_ACCUMULATED
        or match_ts_ns < 0
        or multiplier <= 0
        or multiplier > MAX_MULTIPLIER
    ):
        return False
    signed = quantity if side == 0 else -quantity
    new_net = net + signed
    if new_net < -MAX_QTY or new_net > MAX_QTY:
        return False
    fees += fee
    closing = (net > 0 and side == 1) or (net < 0 and side == 0)
    if closing:
        close_qty = min(abs(net), quantity)
        pnl_per_lot = average - price if side == 0 else price - average
        realized += pnl_per_lot * close_qty * multiplier
        if (net > 0 and new_net < 0) or (net < 0 and new_net > 0):
            average = price
        elif new_net == 0:
            average = 0
    elif net == 0:
        average = price
    else:
        total = net * average + signed * price
        average = (2 * total + new_net) // (2 * new_net)
    state[0] = new_net
    state[1] = average
    state[2] = realized
    state[3] = fees
    state[4] = match_ts_ns
    return True
