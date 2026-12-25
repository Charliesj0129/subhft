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

RK_CLOSE_ROOM is one signed word outside the seqlock: the lots a closing order may
still use, positive for sells, negative for buys, 0 when nothing may close or the
publisher does not know. RiskPublisher stores every row's room first and then
ctl[K_CLOSE_ACK], the last kernel command that room already accounts for. The kernel
reads them in the opposite order (p5_close_hold), so a room is never older than the
ack it is used with.
"""

from __future__ import annotations

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import BORROW, fence_acquire, fence_release, load_acquire, store_release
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
K_CONFIG_STATE = 25
K_EXEMPT_SYNC_FAULT = 26
K_JOURNAL_FULL = 27
K_INGRESS_FAULT = 28
K_POSITION_CONFLICT = 29
K_REDUCE_ONLY = 30
K_CLOSE_ACK = 31
K_LAST_NEW_CMD = 32
K_WIDTH = 64

SYNC_FAULT_EXEMPT = 1
SYNC_FAULT_CONFLICT = 2

RK_VALID = 0
RK_PRICE_CAP = 1
RK_MAX_NOTIONAL = 2
RK_PER_SYM_NOTIONAL = 3
RK_MULT = 4
RK_EXP_START = 5
RK_EXP_END = 6
RK_NET = 7
RK_VER = 8
RK_CLOSE_ROOM = 9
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


@njit(**BORROW)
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


@njit(**BORROW, inline="always")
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


@njit(**BORROW, inline="always")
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


@njit(**BORROW)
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


@njit(**BORROW, inline="always")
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


@njit(**BORROW, inline="always")
def check_notional(mult, max_notional, per_sym_notional, price, qty):
    if mult <= 0 or price > INT64_MAX // mult or price * mult > INT64_MAX // qty:
        return S_OVERFLOW, 0, 0
    notional = price * qty * mult
    if notional > max_notional:
        return R_MAX_NOTIONAL, notional, max_notional
    if notional > per_sym_notional:
        return R_PER_SYMBOL_NOTIONAL, notional, per_sym_notional
    return R_OK, 0, 0


@njit(**BORROW, inline="always")
def check_daily_loss(ctl, now_wall):
    boundary = ((now_wall - RESET_OFFSET_NS) // DAY_NS) * DAY_NS + RESET_OFFSET_NS
    if boundary > ctl[K_DL_BOUNDARY]:
        return S_DAILY_LOSS
    if ctl[K_DL_OPEN_OK] == 0 or now_wall >= ctl[K_DL_VALID_UNTIL]:
        return S_DAILY_LOSS
    return R_OK


@njit(**BORROW, inline="always")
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


@njit(**BORROW, inline="always")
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


R_UNRESOLVED = 30
R_OVERFLOW = 31
R_DL_UNCERTAIN = 32
R_STALE_CONTROL = 33
R_REDUCE_UNVERIFIED = 34
R_DL_AWAITING_MARK = 35
R_DL_HALT = 36
R_DL_SOFT = 37
R_DL_HARD = 38
R_MULT_UNAVAILABLE = 39
R_JOURNAL_FULL = 40
R_CONFIG_RELOAD = 41
R_EXEMPT_SYNC = 42
R_POSITION_CONFLICT = 43
R_CONFLICT_SYNC = 44
R_CLOSE_LIMIT = 45
R_REDUCE_ONLY = 46
P5_REJECT_FIRST = 30
P5_REJECT_LAST = 39
SLOW_LAST = S_REDUCE_BYPASS

REASON_TEXT.update(
    {
        R_UNRESOLVED: "HOTPATH_RISK_ROW_UNRESOLVED",
        R_OVERFLOW: "HOTPATH_RISK_OVERFLOW",
        R_DL_UNCERTAIN: "HOTPATH_DAILY_LOSS_UNCERTAIN",
        R_STALE_CONTROL: "HOTPATH_CONTROL_STALE",
        R_REDUCE_UNVERIFIED: "STORMGUARD_REDUCE_UNVERIFIED",
        R_DL_AWAITING_MARK: "DAILY_LOSS_AWAITING_MARK",
        R_DL_HALT: "DAILY_LOSS_HALT_TRIGGERED",
        R_DL_SOFT: "SOFT_LIMIT",
        R_DL_HARD: "DAILY_LOSS_LIMIT_EXCEEDED",
        R_MULT_UNAVAILABLE: "CONTRACT_MULTIPLIER_UNAVAILABLE",
        R_JOURNAL_FULL: "HOTPATH_JOURNAL_FULL",
        R_CONFIG_RELOAD: "RISK_CONFIG_RELOAD_FAILED",
        R_EXEMPT_SYNC: "HOTPATH_HALT_EXEMPT_SYNC_FAILED",
        R_POSITION_CONFLICT: "POSITION_CONFLICT",
        R_CONFLICT_SYNC: "HOTPATH_POSITION_CONFLICT_SYNC_FAILED",
        R_CLOSE_LIMIT: "PENDING_EXPOSURE_LIMIT",
        R_REDUCE_ONLY: "platform_reduce_only",
    }
)

K_P5_DL_VER = 40
K_P5_DL_MODE = 41
K_P5_DL_FLAGS = 42
K_P5_DL_TOTAL = 43
K_P5_DL_LAST_TOTAL = 44
K_P5_DL_LAST_WALL = 45
K_P5_DL_LAST_MONO = 46
K_P5_DL_GRACE = 47
K_P5_DL_COOLDOWN_UNTIL = 48
K_P5_DL_HARD = 49
K_P5_DL_SOFT = 50
K_P5_DL_RECOVERY = 51
K_P5_DL_COOLDOWN_NS = 52
K_P5_DL_BOUNDARY = 53
K_P5_DL_NEXT_TOTAL = 54
K_P5_DL_ACK = 55
K_P5_KS_SEQ = 56
K_P5_KS_FLAGS = 57
K_P5_KS_UNTIL = 58
K_P5_KS_DAY = 59
K_P5_STALE_REJECTS = 60
K_P5_EXEMPT_BYPASS = 61
K_P5_UNCERTAIN_REJECTS = 62
K_P5_OVERFLOW_REJECTS = 63

DL_MODE_LEGACY = 0
DL_MODE_EXACT = 1
DL_MODE_FAILED = 2

DLF_MARK_PENDING = 1
DLF_HALT = 2
DLF_STALE = 4
DLF_SOFT = 8
DLF_HAS_POSITION = 16

DL_READ_ATTEMPTS = 3
DL_CLAMP = 1 << 62


@njit(**BORROW, inline="always")
def sg_reduces(side, qty, net):
    """StormGuard._intent_reduces_position: positive qty, opposite side, qty <= abs(net)."""
    if qty <= 0 or net == 0:
        return False
    if net > 0:
        return side == SIDE_SELL and qty <= net
    if side != SIDE_BUY:
        return False
    if net == INT64_MIN:
        return True
    return qty <= -net


@njit(**BORROW, inline="always")
def reduces_with_pending(side, qty, net, pending_buys, pending_sells):
    """validators._reduces_with_pending: qty plus same-side pending must fit inside the position.

    Callers validate pending_buys, pending_sells >= 0 first (worst_fill_position).
    """
    if qty <= 0:
        return False
    if net > 0 and side == SIDE_SELL:
        return qty <= net - pending_sells
    if net < 0 and side == SIDE_BUY:
        room = net + pending_buys
        if room == INT64_MIN:
            return True
        return qty <= -room
    return False


@njit(**BORROW, inline="always")
def p5_boundary(now_wall):
    return ((now_wall - RESET_OFFSET_NS) // DAY_NS) * DAY_NS + RESET_OFFSET_NS


@njit(**BORROW)
def p5_dl_write(
    ctl,
    mode,
    flags,
    total,
    last_total,
    last_wall,
    last_mono,
    grace,
    cooldown_until,
    hard,
    soft,
    recovery,
    cooldown_ns,
    boundary,
    next_total,
    ack,
):
    """Seqlock writer for the daily-loss block (single writer: RiskPublisher under its lock)."""
    ver = ctl[K_P5_DL_VER]
    if ver & 1:
        ver += 1
    store_release(ctl, K_P5_DL_VER, ver + 1)
    fence_release()
    ctl[K_P5_DL_MODE] = mode
    ctl[K_P5_DL_FLAGS] = flags
    ctl[K_P5_DL_TOTAL] = total
    ctl[K_P5_DL_LAST_TOTAL] = last_total
    ctl[K_P5_DL_LAST_WALL] = last_wall
    ctl[K_P5_DL_LAST_MONO] = last_mono
    ctl[K_P5_DL_GRACE] = grace
    ctl[K_P5_DL_COOLDOWN_UNTIL] = cooldown_until
    ctl[K_P5_DL_HARD] = hard
    ctl[K_P5_DL_SOFT] = soft
    ctl[K_P5_DL_RECOVERY] = recovery
    ctl[K_P5_DL_COOLDOWN_NS] = cooldown_ns
    ctl[K_P5_DL_BOUNDARY] = boundary
    ctl[K_P5_DL_NEXT_TOTAL] = next_total
    ctl[K_P5_DL_ACK] = ack
    store_release(ctl, K_P5_DL_VER, ver + 2)


@njit(**BORROW)
def p5_dl_fail_closed(ctl):
    """Mark the daily-loss block failed: every opening NEW rejects with R_DL_UNCERTAIN."""
    ver = ctl[K_P5_DL_VER]
    if ver & 1:
        ver += 1
    store_release(ctl, K_P5_DL_VER, ver + 1)
    fence_release()
    ctl[K_P5_DL_MODE] = DL_MODE_FAILED
    store_release(ctl, K_P5_DL_VER, ver + 2)


@njit(**BORROW)
def p5_read_request(ctl):
    """Publisher side: (ok, seq, flags, until, day) of the kernel's latest daily-loss request."""
    seq = load_acquire(ctl, K_P5_KS_SEQ)
    flags = ctl[K_P5_KS_FLAGS]
    until = ctl[K_P5_KS_UNTIL]
    day = ctl[K_P5_KS_DAY]
    fence_acquire()
    if load_acquire(ctl, K_P5_KS_SEQ) != seq:
        return False, 0, 0, 0, 0
    return True, seq, flags, until, day


@njit(**BORROW, inline="always")
def p5_dl_snapshot(ctl):
    """Seqlock snapshot of the daily-loss block; ok is False when every attempt saw a write in progress."""
    for _ in range(DL_READ_ATTEMPTS):
        ver = load_acquire(ctl, K_P5_DL_VER)
        if ver & 1:
            continue
        mode = ctl[K_P5_DL_MODE]
        flags = ctl[K_P5_DL_FLAGS]
        total = ctl[K_P5_DL_TOTAL]
        last_total = ctl[K_P5_DL_LAST_TOTAL]
        last_wall = ctl[K_P5_DL_LAST_WALL]
        last_mono = ctl[K_P5_DL_LAST_MONO]
        grace = ctl[K_P5_DL_GRACE]
        until = ctl[K_P5_DL_COOLDOWN_UNTIL]
        hard = ctl[K_P5_DL_HARD]
        soft = ctl[K_P5_DL_SOFT]
        recovery = ctl[K_P5_DL_RECOVERY]
        cooldown_ns = ctl[K_P5_DL_COOLDOWN_NS]
        boundary = ctl[K_P5_DL_BOUNDARY]
        next_total = ctl[K_P5_DL_NEXT_TOTAL]
        ack = ctl[K_P5_DL_ACK]
        fence_acquire()
        if load_acquire(ctl, K_P5_DL_VER) == ver:
            return (
                True,
                mode,
                flags,
                total,
                last_total,
                last_wall,
                last_mono,
                grace,
                until,
                hard,
                soft,
                recovery,
                cooldown_ns,
                boundary,
                next_total,
                ack,
            )
    return False, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0


@njit(**BORROW, inline="always")
def p5_dl_request(ctl, flags, until, day):
    """Kernel side: publish the shadow daily-loss state Python must adopt (single writer: the kernel).

    day is the reset boundary the decision was made in: max(the published
    boundary, the boundary of now), the boundary Python's check() would hold.
    """
    ctl[K_P5_KS_FLAGS] = flags
    ctl[K_P5_KS_UNTIL] = until
    ctl[K_P5_KS_DAY] = day
    store_release(ctl, K_P5_KS_SEQ, ctl[K_P5_KS_SEQ] + 1)


@njit(**BORROW, inline="always")
def p5_dl_view(ctl, snap, now_wall):
    """Effective daily-loss state at now: the published block, rolled if a boundary passed, plus the kernel shadow.

    Returns (halt, soft, until, stale, total, eff_day).
    """
    flags = snap[2]
    boundary = snap[13]
    day = p5_boundary(now_wall)
    halt = (flags & DLF_HALT) != 0
    eff_day = max(day, boundary)
    if day > boundary:
        soft = False
        until = 0
        stale = False
        total = snap[14]
    else:
        soft = (flags & DLF_SOFT) != 0
        until = snap[8]
        stale = (flags & DLF_STALE) != 0
        total = snap[3]
    if load_acquire(ctl, K_P5_KS_SEQ) != snap[15]:
        ks_flags = ctl[K_P5_KS_FLAGS]
        if ks_flags & DLF_HALT:
            halt = True
        if ctl[K_P5_KS_DAY] >= eff_day:
            soft = (ks_flags & DLF_SOFT) != 0
            until = ctl[K_P5_KS_UNTIL]
    return halt, soft, until, stale, total, eff_day


@njit(**BORROW, inline="always")
def p5_dl_limits(soft, until, total, has_position, net, now_wall, hard, soft_thr, recovery, cooldown_ns):
    """Steps f-j of DailyLossLimitValidator.check: (code, aux0, aux1, new_halt, soft, until)."""
    if soft:
        if -total < recovery and now_wall >= until:
            soft = False
            until = 0
        elif has_position and net == 0 and now_wall >= until:
            return R_OK, 0, 0, False, soft, until
        else:
            return R_DL_SOFT, -total, soft_thr, False, soft, until
    if total >= 0:
        return R_OK, 0, 0, False, soft, until
    loss = -total
    if loss >= hard:
        return R_DL_HARD, loss, hard, True, soft, until
    if loss >= soft_thr:
        return R_DL_SOFT, loss, soft_thr, False, True, now_wall + cooldown_ns
    return R_OK, 0, 0, False, soft, until


@njit(**BORROW, inline="always")
def p5_daily_loss(ctl, net, now_wall, now_mono):
    """DailyLossLimitValidator.check for an order that does not reduce: (code, aux0, aux1)."""
    snap = p5_dl_snapshot(ctl)
    if not snap[0] or snap[1] == DL_MODE_FAILED:
        ctl[K_P5_UNCERTAIN_REJECTS] += 1
        return R_DL_UNCERTAIN, 0, 0
    if snap[1] != DL_MODE_EXACT:
        if check_daily_loss(ctl, now_wall) != R_OK:
            ctl[K_P5_UNCERTAIN_REJECTS] += 1
            return R_DL_UNCERTAIN, 0, 0
        return R_OK, 0, 0
    halt, soft, until, stale, total, eff_day = p5_dl_view(ctl, snap, now_wall)
    if snap[2] & DLF_MARK_PENDING:
        return R_DL_AWAITING_MARK, 0, 0
    grace = snap[7]
    if stale and 0 <= now_wall - snap[5] <= grace and 0 <= now_mono - snap[6] <= grace:
        total = snap[4]
    if halt:
        return R_DL_HALT, 0, 0
    has_position = (snap[2] & DLF_HAS_POSITION) != 0
    code, aux0, aux1, new_halt, new_soft, new_until = p5_dl_limits(
        soft, until, total, has_position, net, now_wall, snap[9], snap[10], snap[11], snap[12]
    )
    if new_halt or new_soft != soft or new_until != until:
        p5_dl_request(ctl, (DLF_HALT if new_halt else 0) | (DLF_SOFT if new_soft else 0), new_until, eff_day)
    return code, aux0, aux1


@njit(**BORROW, inline="always")
def p5_storm_guard(ctl, exempt, sgr, red, now_mono):
    """StormGuard.validate plus the engine's reduce recheck, for a NEW."""
    state = ctl[K_SG_STATE]
    if state < SG_NORMAL or state > SG_HALT:
        return R_STORM_HALT
    reduce_only = False
    if state == SG_HALT or state == SG_STORM:
        if sgr:
            reduce_only = True
        elif not exempt:
            return R_STORM_HALT if state == SG_HALT else R_STORM_BLOCKED
        elif state == SG_HALT:
            ctl[K_P5_EXEMPT_BYPASS] += 1
    thr_us = ctl[K_BP_THR_US]
    start = ctl[K_BP_START_MONO]
    if thr_us > 0 and start > 0 and not exempt and not sgr and max(0, now_mono - start) >= thr_us * 1000:
        return R_BACKPRESSURE
    if reduce_only and not red:
        return R_REDUCE_UNVERIFIED
    return R_OK


@njit(**BORROW, inline="always")
def p5_notional(ctl, mult, max_notional, per_sym_notional, price, qty):
    """MaxNotional then PerSymbolNotional for an order that does not reduce."""
    if mult <= 0:
        return R_MULT_UNAVAILABLE, 0, 0
    if price > INT64_MAX // mult or price * mult > INT64_MAX // qty:
        ctl[K_P5_OVERFLOW_REJECTS] += 1
        return R_OVERFLOW, 0, 0
    notional = price * qty * mult
    if notional > max_notional:
        return R_MAX_NOTIONAL, notional, max_notional
    if notional > per_sym_notional:
        return R_PER_SYMBOL_NOTIONAL, notional, per_sym_notional
    return R_OK, 0, 0


@njit(**BORROW, inline="always")
def p5_position(ctl, side, qty, net, pending_buys, pending_sells):
    """PositionLimitValidator with the pending quantities, including its reduce-only bypass."""
    if side == SIDE_BUY:
        current = net + pending_buys
        if current > INT64_MAX - qty:
            ctl[K_P5_OVERFLOW_REJECTS] += 1
            return R_OVERFLOW, 0, 0
        resulting = current + qty
    else:
        current = net - pending_sells
        if current < INT64_MIN + qty + 1:
            ctl[K_P5_OVERFLOW_REJECTS] += 1
            return R_OVERFLOW, 0, 0
        resulting = current - qty
    if abs(resulting) > ctl[K_MAX_LOTS]:
        same_side = (current > 0 and resulting >= 0) or (current < 0 and resulting <= 0)
        if not (abs(resulting) < abs(current) and same_side):
            return R_POSITION_LIMIT, resulting, ctl[K_MAX_LOTS]
    return R_OK, 0, 0


@njit(**BORROW, inline="always")
def p5_control_gate(ctl, now_mono):
    """Control-plane preconditions of a NEW: armed, fresh, consistent config, guard words in sync, no conflict."""
    if ctl[K_TRADING_ENABLED] == 0:
        return R_DISABLED
    published = ctl[K_PUBLISH_MONO]
    if published < 0 or now_mono < published or now_mono - published > ctl[K_PUBLISH_MAX_AGE]:
        ctl[K_P5_STALE_REJECTS] += 1
        return R_STALE_CONTROL
    if load_acquire(ctl, K_CONFIG_STATE) != 0:
        return R_CONFIG_RELOAD
    fault = load_acquire(ctl, K_EXEMPT_SYNC_FAULT)
    if fault != 0:
        return R_CONFLICT_SYNC if fault == SYNC_FAULT_CONFLICT else R_EXEMPT_SYNC
    if load_acquire(ctl, K_POSITION_CONFLICT) != 0:
        return R_POSITION_CONFLICT
    return R_OK


@njit(**BORROW, inline="always")
def p5_conflict_raised(ctl):
    """True when only cancels may leave: the books disagree, or the word that says so could not be written."""
    return load_acquire(ctl, K_POSITION_CONFLICT) != 0 or load_acquire(ctl, K_EXEMPT_SYNC_FAULT) != 0


@njit(**BORROW, inline="always")
def p5_close_hold(ctl, r, side, qty):
    """The account's closing limit, for a NEW every other check approved.

    Platform reduce-only holds every strategy; HALT holds one that is not halt-exempt. A held order must
    fit RK_CLOSE_ROOM, min(strategy closable, account closable) net of working closes, and no earlier
    command of this kernel may be missing from that room. An unpublished room is 0 and refuses.
    """
    reduce_only = load_acquire(ctl, K_REDUCE_ONLY) != 0
    if not reduce_only:
        state = ctl[K_SG_STATE]
        if (SG_NORMAL <= state < SG_HALT) or ctl[K_HALT_EXEMPT] != 0:
            return R_OK
    if load_acquire(ctl, K_CLOSE_ACK) >= ctl[K_LAST_NEW_CMD]:
        room = load_acquire(r, RK_CLOSE_ROOM)
        if qty > 0 and ((side == SIDE_SELL and qty <= room) or (side == SIDE_BUY and room < 0 and room + qty <= 0)):
            return R_OK
    return R_REDUCE_ONLY if reduce_only else R_CLOSE_LIMIT


@njit(**BORROW, inline="always")
def p5_decide_row(
    ctl,
    valid,
    cap,
    max_notional,
    per_sym_notional,
    mult,
    exp_start,
    exp_end,
    net,
    side,
    price,
    qty,
    now_wall,
    now_mono,
    pending_buys,
    pending_sells,
):
    """The decision over one row snapshot (see risk_decide_new); never returns a slow code."""
    code = p5_control_gate(ctl, now_mono)
    if code != R_OK:
        return code, 0, 0
    if valid == 0:
        return R_UNRESOLVED, 0, 0
    if side != SIDE_BUY and side != SIDE_SELL:
        return R_INVALID_SIDE, 0, 0
    if worst_fill_position(net, pending_buys, pending_sells)[0] != R_OK:
        ctl[K_P5_OVERFLOW_REJECTS] += 1
        return R_OVERFLOW, 0, 0
    sgr = sg_reduces(side, qty, net)
    red = reduces_with_pending(side, qty, net, pending_buys, pending_sells)
    code = p5_storm_guard(ctl, ctl[K_HALT_EXEMPT] != 0, sgr, red, now_mono)
    if code != R_OK:
        return code, 0, 0
    if price <= 0:
        return R_PRICE_ZERO, 0, 0
    if qty <= 0:
        return R_QTY_ZERO, 0, 0
    if price > cap:
        return R_PRICE_CAP, price, cap
    if not red:
        code, aux0, aux1 = p5_notional(ctl, mult, max_notional, per_sym_notional, price, qty)
        if code != R_OK:
            return code, aux0, aux1
    code, aux0, aux1 = p5_position(ctl, side, qty, net, pending_buys, pending_sells)
    if code != R_OK or red:
        return code, aux0, aux1
    code, aux0, aux1 = p5_daily_loss(ctl, net, now_wall, now_mono)
    if code != R_OK:
        return code, aux0, aux1
    if ctl[K_EXPIRY_ENABLED] != 0 and exp_start <= now_wall < exp_end:
        return R_EXPIRY, 0, 0
    return R_OK, 0, 0


@njit(**BORROW, inline="always")
def risk_decide_new(ctl, rk, s, side, price, qty, now_wall, now_mono, pending_buys, pending_sells):
    """Exact kernel decision for one NEW (P5): the RiskEngine.evaluate verdict, never a slow code.

    pending_buys / pending_sells are the strategy's outstanding same-symbol
    quantities, excluding this order (0, 0 matches today's assembly, which
    wires no pending provider into RiskEngine).

    risk_decide_new returns every NEW decision inside the kernel; no code it
    returns is a slow code, so nothing reaches OP_SLOW_INTENT. It mirrors
    RiskEngine.evaluate for a NEW intent with the production validator list:
    StormGuard.validate (state policy, halt-exempt rule, back-pressure), the
    engine's STORMGUARD_REDUCE_UNVERIFIED recheck, then PriceBand, MaxNotional,
    PerSymbolNotional, PositionLimit, DailyLossLimit and ExpiringContract.

    What used to be a slow code:
      S_UNRESOLVED     -> R_UNRESOLVED (fail closed: the row was never published)
      S_EXEMPT         -> StormGuard._validate_locked ported (HALT/STORM: reducing
                          first, then the halt-exempt bypass; HALT_EXEMPT counted
                          in K_P5_EXEMPT_BYPASS like stormguard_halt_exempt_bypass_total)
      S_OVERFLOW       -> R_OVERFLOW (int64 overflow, negative pending) or
                          R_MULT_UNAVAILABLE (CONTRACT_MULTIPLIER_UNAVAILABLE)
      S_DAILY_LOSS     -> DailyLossLimitValidator.check ported over the published
                          daily-loss block (K_P5_DL_*); the next trading day's
                          total is published ahead (K_P5_DL_NEXT_TOTAL) so a
                          boundary crossing is decided in the kernel; a torn or
                          failed block rejects with R_DL_UNCERTAIN, and a block
                          never published (mode 0) falls back to the K_DL_*
                          summary, rejecting with R_DL_UNCERTAIN where it is not open
      S_STALE_CONTROL  -> R_STALE_CONTROL, counted in K_P5_STALE_REJECTS
      (new)            -> R_CONFIG_RELOAD while K_CONFIG_STATE is set: RiskEngine
                          rejects every non-cancel intent with RISK_CONFIG_RELOAD_FAILED
                          (or RISK_CONFIG_CHANGED when a reload lands mid-evaluate)
                          until a reload completes; RiskEngine sets the word the moment
                          a reload begins and RiskPublisher clears it only after it
                          republished every limit from the reloaded config
      (new)            -> R_EXEMPT_SYNC while K_EXEMPT_SYNC_FAULT is set: a halt-exempt
                          revocation could not be written to K_HALT_EXEMPT, so no NEW is
                          decided until RiskPublisher re-reads the exemption set
      (new)            -> R_POSITION_CONFLICT while K_POSITION_CONFLICT is set: the
                          platform's and the broker's positions disagree, so nothing but
                          a cancel may leave, in every state and for every strategy
                          (StormGuard POSITION_CONFLICT); R_CONFLICT_SYNC when the word
                          could not be written, until the next publish cycle
      (new)            -> R_CLOSE_LIMIT (HALT) or R_REDUCE_ONLY (platform reduce-only)
                          for an otherwise approved order that does not fit what the
                          account can still close (p5_close_hold). RiskEngine.evaluate
                          has no such check: SharedAdmission and OrderAdapter refuse it
      S_REDUCE_BYPASS  -> reduces_with_pending (validators._reduces_with_pending)
                          and sg_reduces (StormGuard._intent_reduces_position)
                          computed from the kernel net and the pending buy/sell
                          quantities passed in

    Daily-loss mutations: where DailyLossLimitValidator.check would latch the
    hard stop, trigger the soft limit or release a recovered soft limit, the
    kernel records the resulting state in kernel-owned words (K_P5_KS_*) and
    bumps K_P5_KS_SEQ; until the publisher acknowledges that sequence
    (K_P5_DL_ACK) the kernel decides from that shadow state. RiskPublisher
    applies the same mutation to the validator on its next cycle or on_pnl.

    The daily-loss block is a seqlock (K_P5_DL_VER odd while written). Kernel
    counters K_P5_* are written only by the kernel thread.
    """
    r = rk[s]
    ok, valid, cap, max_notional, per_sym, mult, exp_start, exp_end = rk_read_row(r)
    if not ok:
        return R_TORN_ROW, 0, 0
    code, aux0, aux1 = p5_decide_row(
        ctl,
        valid,
        cap,
        max_notional,
        per_sym,
        mult,
        exp_start,
        exp_end,
        r[RK_NET],
        side,
        price,
        qty,
        now_wall,
        now_mono,
        pending_buys,
        pending_sells,
    )
    if code == R_OK:
        code = p5_close_hold(ctl, r, side, qty)
    return code, aux0, aux1


@njit(**BORROW, inline="always")
def p5_post_approve_safety(ctl, rk, s, side, qty, pending_buys, pending_sells):
    """RiskEngine.create_command's HALT safety test: halt-exempt, or the command reduces with pending."""
    if ctl[K_HALT_EXEMPT] != 0:
        return True
    return reduces_with_pending(side, qty, rk[s, RK_NET], pending_buys, pending_sells)


@njit(**BORROW, inline="always")
def p5_post_approve_code(ctl, rk, s, side, qty, sg):
    """Last look at an approved NEW before its row is published; sg is the state stamped into the row."""
    if p5_conflict_raised(ctl):
        return R_POSITION_CONFLICT
    if sg != SG_HALT:
        return R_OK
    if not p5_post_approve_safety(ctl, rk, s, side, qty, 0, 0):
        return R_HALT_POST_APPROVE
    return p5_close_hold(ctl, rk[s], side, qty)
