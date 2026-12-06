"""Per-intent risk decision for kernel NEW orders.

Parity contract: risk/engine.py RiskEngine.evaluate + create_command with the
production validator list (StormGuard, PriceBand, MaxNotional,
PerSymbolNotional, PositionLimit, DailyLossLimit, ExpiringContract). Every
value that Python caches or mutates is published by the control plane into
ctl/rk. Anything the kernel cannot decide without a Python-visible mutation
returns a SLOW code and the intent goes through the real RiskEngine.

The kernel never takes a reduce-only bypass on its own: the checks run as if
the order did not reduce, and an order that only a bypass would let through
goes to the slow path, where the RiskEngine reads the live position store.
The kernel's own net position (RK_NET) can lag a fill by one publish cycle,
so it is never the reason an order is approved.

Each rk row is a seqlock: the publisher (rk_write_row, single writer under
RiskPublisher._lock) makes RK_VER odd with a release store, writes the
limits, then makes it even again with a release store. The kernel snapshots
the limits between two acquire loads of RK_VER and uses the snapshot only if
both are the same even value; after RK_READ_ATTEMPTS failed snapshots the NEW
is rejected with R_TORN_ROW (fail closed). RK_NET is outside the seqlock:
the kernel thread is its only writer. A row written directly with RK_VER
left at 0 (tests, scratch rigs) reads as a stable row.
"""

from __future__ import annotations

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import fence_acquire, fence_release, load_acquire, store_release
from hft_platform.hotpath.layout import SIDE_BUY, SIDE_SELL

K_SG_STATE = 0
K_HALT_EXEMPT = 1
K_BP_THR_US = 2
K_BP_START_MONO = 3
K_DL_OPEN_OK = 4
K_DL_VALID_UNTIL = 5
K_DL_BOUNDARY = 6
K_DL_ESCALATE = 7
K_EXPIRY_ENABLED = 8
K_MAX_LOTS = 9
K_TRADING_ENABLED = 10
K_CLOCK_MODE = 11
K_NOW_WALL = 12
K_NOW_MONO = 13
K_TSC0 = 14
K_WALL0 = 15
K_MONO0 = 16
K_STOP = 17
K_INTENT_ID_BASE = 18
K_CMD_ID_BASE = 19
K_PUBLISH_MONO = 20
K_PUBLISH_MAX_AGE = 21
K_CLK_SEQ = 22
K_BATCH = 23
K_FAULT_ACK = 24
K_WIDTH = 32

RK_VALID = 0
RK_PRICE_CAP = 1
RK_MAX_NOTIONAL = 2
RK_PER_SYM_NOTIONAL = 3
RK_MULT = 4
RK_EXP_START = 5
RK_EXP_END = 6
RK_NET = 7
RK_VER = 8
RK_WIDTH = 16
RK_READ_ATTEMPTS = 3

SG_NORMAL = 0
SG_WARM = 1
SG_STORM = 2
SG_HALT = 3

R_OK = 0
R_STORM_HALT = 1
R_STORM_BLOCKED = 2
R_BACKPRESSURE = 3
R_PRICE_ZERO = 4
R_QTY_ZERO = 5
R_PRICE_CAP = 6
R_MAX_NOTIONAL = 7
R_PER_SYMBOL_NOTIONAL = 8
R_POSITION_LIMIT = 9
R_EXPIRY = 10
R_HALT_POST_APPROVE = 11
R_DISABLED = 12
R_CMD_RING_FULL = 13
R_INVALID_SIDE = 14
R_TORN_ROW = 15
R_FAULTED = 16
SLOW_FIRST = 20
S_UNRESOLVED = 20
S_EXEMPT = 21
S_OVERFLOW = 22
S_DAILY_LOSS = 23
S_STALE_CONTROL = 24
S_REDUCE_BYPASS = 25

REASON_TEXT = {
    R_STORM_HALT: "STORMGUARD_HALT",
    R_STORM_BLOCKED: "STORMGUARD_STORM_BLOCKED",
    R_BACKPRESSURE: "BROKER_BACKPRESSURE",
    R_PRICE_ZERO: "PRICE_ZERO_OR_NEG",
    R_QTY_ZERO: "QTY_ZERO_OR_NEG",
    R_PRICE_CAP: "PRICE_EXCEEDS_CAP",
    R_MAX_NOTIONAL: "MAX_NOTIONAL_EXCEEDED",
    R_PER_SYMBOL_NOTIONAL: "PER_SYMBOL_NOTIONAL_EXCEEDED",
    R_POSITION_LIMIT: "POSITION_LIMIT_EXCEEDED",
    R_EXPIRY: "EXPIRY_CUTOFF",
    R_HALT_POST_APPROVE: "HALT_BLOCKED_POST_APPROVE",
    R_DISABLED: "HOTPATH_TRADING_DISABLED",
    R_CMD_RING_FULL: "HOTPATH_COMMAND_RING_FULL",
    R_INVALID_SIDE: "INVALID_SIDE",
    R_TORN_ROW: "HOTPATH_RISK_ROW_TORN",
    R_FAULTED: "HOTPATH_FAULT_LATCHED",
}

DAY_NS = 86_400_000_000_000
RESET_OFFSET_NS = 75_600_000_000_000
INT64_MAX = 9_223_372_036_854_775_807
INT64_MIN = -9_223_372_036_854_775_808


def new_control(n_symbols: int) -> tuple[np.ndarray, np.ndarray]:
    ctl = np.zeros(K_WIDTH, dtype=np.int64)
    rk = np.zeros((n_symbols, RK_WIDTH), dtype=np.int64)
    return ctl, rk


@njit(cache=True, nogil=True)
def worst_fill_position(net, pending_buys, pending_sells):
    """Largest absolute position over all independently filling pending orders.

    Return a slow-path code when the nonnegative totals or either extreme
    cannot be represented safely as int64. This is not wired to RiskEngine.
    """
    if pending_buys < 0 or pending_sells < 0:
        return S_OVERFLOW, 0
    if net > INT64_MAX - pending_buys or net <= INT64_MIN + pending_sells:
        return S_OVERFLOW, 0
    return R_OK, max(abs(net + pending_buys), abs(net - pending_sells))


@njit(cache=True, nogil=True, inline="always")
def reduces(side, qty, net):
    if qty <= 0 or net == 0:
        return False
    if net > 0:
        if side == SIDE_BUY:
            return False
        magnitude = net
    else:
        if side != SIDE_BUY:
            return False
        if net == INT64_MIN:
            return True
        magnitude = -net
    return qty <= magnitude or qty - magnitude < magnitude


@njit(cache=True, nogil=True, inline="always")
def check_storm_guard(ctl, exempt, now_mono):
    state = ctl[K_SG_STATE]
    if state < SG_NORMAL or state > SG_HALT:
        return R_STORM_HALT
    if state == SG_HALT or state == SG_STORM:
        if exempt:
            return S_EXEMPT
        return R_STORM_HALT if state == SG_HALT else R_STORM_BLOCKED
    thr_us = ctl[K_BP_THR_US]
    start = ctl[K_BP_START_MONO]
    if thr_us > 0 and start > 0 and not exempt:
        if max(0, now_mono - start) >= thr_us * 1000:
            return R_BACKPRESSURE
    return R_OK


@njit(cache=True, nogil=True)
def rk_write_row(rk, s, price_cap, max_notional, per_sym_notional, mult, exp_start, exp_end):
    """Seqlock writer for one rk row (single writer); RK_NET is not touched."""
    r = rk[s]
    ver = r[RK_VER]
    store_release(r, RK_VER, ver + 1)
    fence_release()
    r[RK_PRICE_CAP] = price_cap
    r[RK_MAX_NOTIONAL] = max_notional
    r[RK_PER_SYM_NOTIONAL] = per_sym_notional
    r[RK_MULT] = mult
    r[RK_EXP_START] = exp_start
    r[RK_EXP_END] = exp_end
    r[RK_VALID] = 1
    store_release(r, RK_VER, ver + 2)


@njit(cache=True, nogil=True, inline="always")
def rk_read_row(r):
    """Seqlock snapshot: (ok, valid, cap, max_notional, per_sym_notional, mult, exp_start, exp_end)."""
    for _ in range(RK_READ_ATTEMPTS):
        ver = load_acquire(r, RK_VER)
        if ver & 1:
            continue
        valid = r[RK_VALID]
        cap = r[RK_PRICE_CAP]
        max_notional = r[RK_MAX_NOTIONAL]
        per_sym = r[RK_PER_SYM_NOTIONAL]
        mult = r[RK_MULT]
        exp_start = r[RK_EXP_START]
        exp_end = r[RK_EXP_END]
        fence_acquire()
        if load_acquire(r, RK_VER) == ver:
            return True, valid, cap, max_notional, per_sym, mult, exp_start, exp_end
    return False, 0, 0, 0, 0, 0, 0, 0


@njit(cache=True, nogil=True, inline="always")
def check_notional(mult, max_notional, per_sym_notional, price, qty):
    if mult <= 0 or price > INT64_MAX // mult or price * mult > INT64_MAX // qty:
        return S_OVERFLOW, 0, 0
    notional = price * qty * mult
    if notional > max_notional:
        return R_MAX_NOTIONAL, notional, max_notional
    if notional > per_sym_notional:
        return R_PER_SYMBOL_NOTIONAL, notional, per_sym_notional
    return R_OK, 0, 0


@njit(cache=True, nogil=True, inline="always")
def check_daily_loss(ctl, now_wall):
    boundary = ((now_wall - RESET_OFFSET_NS) // DAY_NS) * DAY_NS + RESET_OFFSET_NS
    if boundary > ctl[K_DL_BOUNDARY]:
        return S_DAILY_LOSS
    if ctl[K_DL_OPEN_OK] == 0 or now_wall >= ctl[K_DL_VALID_UNTIL]:
        return S_DAILY_LOSS
    return R_OK


@njit(cache=True, nogil=True, inline="always")
def check_opening(
    ctl, cap, max_notional, per_sym_notional, mult, exp_start, exp_end, net, side, price, qty, now_wall, now_mono
):
    code = check_storm_guard(ctl, ctl[K_HALT_EXEMPT] != 0, now_mono)
    if code != R_OK:
        return code, 0, 0
    if price <= 0:
        return R_PRICE_ZERO, 0, 0
    if qty <= 0:
        return R_QTY_ZERO, 0, 0
    if price > cap:
        return R_PRICE_CAP, price, cap
    code, aux0, aux1 = check_notional(mult, max_notional, per_sym_notional, price, qty)
    if code != R_OK:
        return code, aux0, aux1
    if side == SIDE_BUY:
        if net > INT64_MAX - qty:
            return S_OVERFLOW, 0, 0
        resulting = net + qty
    else:
        if net <= INT64_MIN + qty:
            return S_OVERFLOW, 0, 0
        resulting = net - qty
    if abs(resulting) > ctl[K_MAX_LOTS]:
        return R_POSITION_LIMIT, resulting, ctl[K_MAX_LOTS]
    code = check_daily_loss(ctl, now_wall)
    if code != R_OK:
        return code, 0, 0
    if ctl[K_EXPIRY_ENABLED] != 0 and exp_start <= now_wall < exp_end:
        return R_EXPIRY, 0, 0
    return R_OK, 0, 0


@njit(cache=True, nogil=True, inline="always")
def risk_check_new(ctl, rk, s, side, price, qty, now_wall, now_mono):
    if ctl[K_TRADING_ENABLED] == 0:
        return R_DISABLED, 0, 0
    if ctl[K_DL_ESCALATE] != 0:
        return S_DAILY_LOSS, 0, 0
    published = ctl[K_PUBLISH_MONO]
    if published < 0 or now_mono < published or now_mono - published > ctl[K_PUBLISH_MAX_AGE]:
        return S_STALE_CONTROL, 0, 0
    r = rk[s]
    ok, valid, cap, max_notional, per_sym, mult, exp_start, exp_end = rk_read_row(r)
    if not ok:
        return R_TORN_ROW, 0, 0
    if valid == 0:
        return S_UNRESOLVED, 0, 0
    if side != SIDE_BUY and side != SIDE_SELL:
        return R_INVALID_SIDE, 0, 0
    net = r[RK_NET]
    code, aux0, aux1 = check_opening(
        ctl, cap, max_notional, per_sym, mult, exp_start, exp_end, net, side, price, qty, now_wall, now_mono
    )
    if code != R_OK and code < SLOW_FIRST and price > 0 and qty > 0 and reduces(side, qty, net):
        return S_REDUCE_BYPASS, 0, 0
    return code, aux0, aux1
