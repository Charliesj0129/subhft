"""R47 maker decision logic compiled over int64 state rows.

Parity contract: strategies/r47_maker.py R47MakerStrategy with the live
config (config/live/strategies.yaml R47_MAKER_TMF). Order-id strings stay in
the Python wrapper; the kernel only sees whether a side has tracked orders.
Float paths keep CPython semantics: float floor division follows
float_divmod, round() is round-half-even, entropy terms come from a table
computed by CPython itself, so the result is bit-identical.
"""

from __future__ import annotations

import math

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import BORROW
from hft_platform.hotpath.layout import SIDE_BUY, SIDE_SELL

ST_POS = 0
ST_POS_SET = 1
ST_PEND_B = 2
ST_PEND_S = 3
ST_LAST_BID = 4
ST_LAST_ASK = 5
ST_LAST_Q_NS = 6
ST_TRK_B = 7
ST_TRK_S = 8
ST_CTX_POS = 9
ST_ENABLED = 10
ST_CLS_BID = 11
ST_CLS_ASK = 12
ST_CLS_PREV = 13
ST_FE_HAS_PREV = 14
ST_FE_L1B = 15
ST_FE_L1A = 16
ST_FE_PPM = 17
ST_FE_QNEXT = 18
ST_PE_QLEN = 19
ST_PE_DQLEN = 20
ST_PE_DQHEAD = 21
ST_PE_WARM = 22
ST_MFG_COUNT = 23
ST_MFG_WARM = 24
ST_NET_POS = 25
ST_WIDTH = 32

FL_PE_H = 0
FL_MFG_EMA = 1
FL_MFG_STD = 2
FL_MFG_Z = 3
FL_WIDTH = 4

G_STATS = 0
G_QIW_B = 1
G_QIW_S = 2
G_SPREAD_BLK = 3
G_QUOTES = 4
G_NONPOS = 5
G_QI_WIDENED = 6
G_MFG_SKEWED = 7
G_INTENT_SEQ = 8
G_CMD_ID = 9
G_SLOW = 10
G_REJECT = 11
G_STALE_SKIP = 12
G_CMD_FULL = 13
G_EVENTS = 14
G_FAULT = 15
G_WIDTH = 32

CF_SPREAD_THR = 0
CF_STALE_MAX = 1
CF_COOLDOWN_NS = 2
CF_QI_WIDEN_TICKS = 3
CF_MAX_POS = 4
CF_STALE_EVENT_NS = 5
CF_PRICE_SCALE = 6
CF_QI_ENABLED = 7
CF_CLS_ENABLED = 8
CF_LOG_INTERVAL = 9
CF_TTL_NS = 10
CF_WIDTH = 16
LOG_INTERVAL = 500
"""cf[CF_LOG_INTERVAL] as the engine sets it; r47_on_stats has a literal-divisor path for it."""
PRICE_SCALE = 10_000
"""cf[CF_PRICE_SCALE] as the engine sets it (x10000); r47_generate has a literal-divisor path for it."""

CFF_QI_THR = 0
CFF_MFG_Z = 1
CFF_MFG_ALPHA = 2
CFF_PE_HMAX = 3
CFF_PE_WIDE_H = 4
CFF_MFG_MIN_STD = 5
CFF_WIDTH = 8

PE_D = 4
PE_PATTERNS = 24
PE_WINDOW = 97
PE_MIN_SAMPLES = 20
MFG_WARM_COUNT = 200
QUALITY_CORRUPT = 11
QUALITY_PARTIAL = 16

IB_KIND = 0
IB_SIDE = 1
IB_PRICE = 2
IB_QTY = 3
IB_WIDTH = 4
IB_ROWS = 8
R47_QTY = 1

IBK_NEW = 1
IBK_CANCEL = 2
IBK_CANCEL_STALE = 3


def pe_term_table() -> np.ndarray:
    tab = np.zeros((PE_WINDOW + 1, PE_WINDOW + 1), dtype=np.float64)
    for n in range(1, PE_WINDOW + 1):
        for c in range(1, n + 1):
            p = c / n
            tab[n, c] = p * math.log2(p)
    return tab


def new_state(n_symbols: int) -> dict[str, np.ndarray]:
    st = np.zeros((n_symbols, ST_WIDTH), dtype=np.int64)
    fl = np.zeros((n_symbols, FL_WIDTH), dtype=np.float64)
    fl[:, FL_PE_H] = 1.0
    fl[:, FL_MFG_STD] = 1.0
    return {
        "st": st,
        "fl": fl,
        "pe_q": np.zeros((n_symbols, PE_D), dtype=np.int64),
        "pe_dq": np.zeros((n_symbols, PE_WINDOW), dtype=np.int64),
        "pe_cnt": np.zeros((n_symbols, PE_PATTERNS), dtype=np.int64),
        "g": np.zeros(G_WIDTH, dtype=np.int64),
        "pe_tab": pe_term_table(),
        "ib": np.zeros((IB_ROWS, IB_WIDTH), dtype=np.int64),
    }


@njit(**BORROW, inline="always")
def py_float_floordiv(x, y):
    mod = np.fmod(x, y)
    div = (x - mod) / y
    if mod != 0.0:
        if (y < 0.0) != (mod < 0.0):
            div -= 1.0
    if div != 0.0:
        floordiv = math.floor(div)
        if div - floordiv > 0.5:
            floordiv += 1.0
    else:
        floordiv = math.copysign(0.0, x / y)
    return floordiv


@njit(**BORROW, inline="always")
def py_round_half_even(x):
    r = math.floor(x)
    d = x - r
    if d > 0.5:
        r += 1.0
    elif d == 0.5:
        if np.fmod(r, 2.0) != 0.0:
            r += 1.0
    return int(r)


@njit(**BORROW, inline="always")
def seed_local_pos(st, s):
    if st[s, ST_POS_SET] == 0:
        ctx = st[s, ST_CTX_POS]
        if ctx != 0:
            st[s, ST_POS] = ctx
            st[s, ST_POS_SET] = 1
    return st[s, ST_POS] if st[s, ST_POS_SET] != 0 else 0


@njit(**BORROW, inline="always")
def push_ib(ib, g, n, kind, side, price, qty):
    """Append one intent row and return the new count.

    A row that does not fit is not written: the count comes back unchanged
    and g[G_FAULT] is raised, the kernel's sticky fault that disables NEW
    until the control plane acknowledges it. Callers update their own state
    only when the count advanced, so a dropped cancel stays tracked and a
    dropped NEW holds no pending slot.
    """
    if n < 0 or n >= ib.shape[0]:
        g[G_FAULT] += 1
        return n
    ib[n, IB_KIND] = kind
    ib[n, IB_SIDE] = side
    ib[n, IB_PRICE] = price
    ib[n, IB_QTY] = qty
    return n + 1


@njit(**BORROW, inline="always")
def r47_on_stats(st, fl, g, cf, cff, s, mid_x2, spread, imb, now_ns, ib):
    g[G_STATS] += 1
    if mid_x2 <= 0 or spread <= 0:
        return 0
    n = 0
    stale_max = cf[CF_STALE_MAX]
    if stale_max > 0:
        mid_scaled = mid_x2 // 2
        last_bid = st[s, ST_LAST_BID]
        if last_bid > 0 and abs(mid_scaled - last_bid) > stale_max:
            if st[s, ST_TRK_B] != 0:
                m = push_ib(ib, g, n, IBK_CANCEL_STALE, SIDE_BUY, 0, 0)
                if m != n:
                    n = m
                    st[s, ST_TRK_B] = 0
                    st[s, ST_LAST_BID] = 0
        last_ask = st[s, ST_LAST_ASK]
        if last_ask > 0 and abs(last_ask - mid_scaled) > stale_max:
            if st[s, ST_TRK_S] != 0:
                m = push_ib(ib, g, n, IBK_CANCEL_STALE, SIDE_SELL, 0, 0)
                if m != n:
                    n = m
                    st[s, ST_TRK_S] = 0
                    st[s, ST_LAST_ASK] = 0
    blocked = spread < cf[CF_SPREAD_THR]
    if blocked:
        g[G_SPREAD_BLK] += 1
    else:
        n = r47_generate(st, fl, g, cf, cff, s, mid_x2, spread, imb, now_ns, ib, n)
    log_every = cf[CF_LOG_INTERVAL]
    if log_every == LOG_INTERVAL:
        if g[G_STATS] % LOG_INTERVAL == 1:
            seed_local_pos(st, s)
    elif log_every > 0 and g[G_STATS] % log_every == 1:
        seed_local_pos(st, s)
    return n


@njit(**BORROW, inline="always")
def _round_outward(bid, ask, ps):
    """Bid down and ask up to a multiple of ps; the literal divisor saves two ~23-cycle idivs."""
    if ps == PRICE_SCALE:
        return (bid // PRICE_SCALE) * PRICE_SCALE, -(-ask // PRICE_SCALE) * PRICE_SCALE
    return (bid // ps) * ps, -(-ask // ps) * ps


@njit(**BORROW, inline="always")
def r47_generate(st, fl, g, cf, cff, s, mid_x2, spread, imb, now_ns, ib, n):
    last_q = st[s, ST_LAST_Q_NS]
    if last_q > 0 and (now_ns - last_q) < cf[CF_COOLDOWN_NS]:
        return n
    mfg_bid = 0
    mfg_ask = 0
    if st[s, ST_MFG_WARM] != 0 and fl[s, FL_MFG_Z] > cff[CFF_MFG_Z]:
        tick = max(1, spread * 50 // 100)
        skew_mult = min(3, int(fl[s, FL_MFG_Z] - cff[CFF_MFG_Z] + 1.0))
        widen = tick * skew_mult
        g[G_MFG_SKEWED] += 1
        ema = fl[s, FL_MFG_EMA]
        if ema > 0.0:
            mfg_ask = widen
        elif ema < 0.0:
            mfg_bid = widen
    pos = seed_local_pos(st, s)
    imbalance_adj = int(py_float_floordiv(imb * spread * 20 * 2, 100.0))
    micro_x2 = mid_x2 + imbalance_adj
    tick_size = max(1, spread * 50 // 100)
    skew_x2 = (-(pos * tick_size * 2)) // 5
    fair_x2 = micro_x2 + skew_x2
    half_spread = max(1, spread // 2)
    pe_mult = 2 if (st[s, ST_PE_WARM] != 0 and fl[s, FL_PE_H] < cff[CFF_PE_WIDE_H]) else 1
    base_width = max(tick_size, half_spread) * pe_mult
    qi_bid = g[G_QIW_B] * cf[CF_PRICE_SCALE]
    qi_ask = g[G_QIW_S] * cf[CF_PRICE_SCALE]
    bid = (fair_x2 - (base_width + mfg_bid + qi_bid) * 2) // 2
    ask = (fair_x2 + (base_width + mfg_ask + qi_ask) * 2) // 2
    ps = cf[CF_PRICE_SCALE]
    bid, ask = _round_outward(bid, ask, ps)
    if bid <= 0 or ask <= 0:
        g[G_NONPOS] += 1
        return n
    max_pos = cf[CF_MAX_POS]
    pend_b = st[s, ST_PEND_B]
    pend_s = st[s, ST_PEND_S]
    last_bid = st[s, ST_LAST_BID]
    last_ask = st[s, ST_LAST_ASK]
    bid_moved = last_bid == 0 or bid != last_bid
    ask_moved = last_ask == 0 or ask != last_ask
    can_buy = pos + pend_b < max_pos and pos < max_pos
    can_sell = pos - pend_s > -max_pos and pos > -max_pos
    if bid_moved and st[s, ST_TRK_B] != 0:
        m = push_ib(ib, g, n, IBK_CANCEL, SIDE_BUY, 0, 0)
        if m != n:
            n = m
            st[s, ST_TRK_B] = 0
    if ask_moved and st[s, ST_TRK_S] != 0:
        m = push_ib(ib, g, n, IBK_CANCEL, SIDE_SELL, 0, 0)
        if m != n:
            n = m
            st[s, ST_TRK_S] = 0
    quoted = False
    if can_buy and bid_moved:
        m = push_ib(ib, g, n, IBK_NEW, SIDE_BUY, bid, R47_QTY)
        if m != n:
            n = m
            st[s, ST_PEND_B] = pend_b + R47_QTY
            st[s, ST_LAST_BID] = bid
            g[G_QUOTES] += 1
            quoted = True
    if can_sell and ask_moved:
        m = push_ib(ib, g, n, IBK_NEW, SIDE_SELL, ask, R47_QTY)
        if m != n:
            n = m
            st[s, ST_PEND_S] = pend_s + R47_QTY
            st[s, ST_LAST_ASK] = ask
            g[G_QUOTES] += 1
            quoted = True
    if quoted:
        st[s, ST_LAST_Q_NS] = now_ns
    return n


@njit(**BORROW, inline="always")
def pe_rank_id(q, qlen):
    v0 = q[qlen % PE_D]
    v1 = q[(qlen + 1) % PE_D]
    v2 = q[(qlen + 2) % PE_D]
    v3 = q[(qlen + 3) % PE_D]
    vals = (v0, v1, v2, v3)
    r0 = 0
    r1 = 0
    r2 = 0
    r3 = 0
    for j in range(PE_D):
        vj = vals[j]
        if vj < v0:
            r0 += 1
        if vj < v1 or (vj == v1 and j < 1):
            r1 += 1
        if vj < v2 or (vj == v2 and j < 2):
            r2 += 1
        if vj < v3 or (vj == v3 and j < 3):
            r3 += 1
    c0 = (1 if r1 < r0 else 0) + (1 if r2 < r0 else 0) + (1 if r3 < r0 else 0)
    c1 = (1 if r2 < r1 else 0) + (1 if r3 < r1 else 0)
    c2 = 1 if r3 < r2 else 0
    return c0 * 6 + c1 * 2 + c2


@njit(**BORROW, inline="always")
def pe_update(st, fl, pe_q, pe_dq, pe_cnt, pe_tab, cff, s, ppm):
    qlen = st[s, ST_PE_QLEN]
    pe_q[s, qlen % PE_D] = ppm
    qlen += 1
    st[s, ST_PE_QLEN] = qlen
    if qlen < PE_D:
        return
    pid = pe_rank_id(pe_q[s], qlen)
    dqlen = st[s, ST_PE_DQLEN]
    head = st[s, ST_PE_DQHEAD]
    if dqlen == PE_WINDOW:
        old = pe_dq[s, head]
        pe_cnt[s, old] -= 1
        pe_dq[s, head] = pid
        head += 1
        if head == PE_WINDOW:
            head = 0
        st[s, ST_PE_DQHEAD] = head
    else:
        tail = head + dqlen
        if tail >= PE_WINDOW:
            tail -= PE_WINDOW
        pe_dq[s, tail] = pid
        dqlen += 1
        st[s, ST_PE_DQLEN] = dqlen
    pe_cnt[s, pid] += 1
    n = st[s, ST_PE_DQLEN]
    if n < PE_MIN_SAMPLES:
        return
    st[s, ST_PE_WARM] = 1
    h = 0.0
    cnt = pe_cnt[s]
    for k in range(PE_PATTERNS):
        c = cnt[k]
        if c > 0:
            h -= pe_tab[n, c]
    fl[s, FL_PE_H] = h / cff[CFF_PE_HMAX]


@njit(**BORROW, inline="always")
def r47_on_features(st, fl, g, cf, cff, pe_q, pe_dq, pe_cnt, pe_tab, s, l1b, l1a, ppm, qflags):
    if qflags & QUALITY_CORRUPT:
        return
    pe_update(st, fl, pe_q, pe_dq, pe_cnt, pe_tab, cff, s, ppm)
    g[G_QIW_B] = 0
    g[G_QIW_S] = 0
    if cf[CF_QI_ENABLED] != 0:
        total = l1b + l1a
        if total > 0:
            qi = (l1b - l1a) / total
            if qi > cff[CFF_QI_THR]:
                g[G_QIW_S] = cf[CF_QI_WIDEN_TICKS]
                g[G_QI_WIDENED] += 1
            elif qi < -cff[CFF_QI_THR]:
                g[G_QIW_B] = cf[CF_QI_WIDEN_TICKS]
                g[G_QI_WIDENED] += 1


@njit(**BORROW, inline="always")
def r47_on_tick(st, fl, cff, s, direction, volume):
    if direction == 0:
        return
    vol = volume if volume != 0 else 1
    cnt = st[s, ST_MFG_COUNT] + 1
    st[s, ST_MFG_COUNT] = cnt
    if cnt > MFG_WARM_COUNT:
        st[s, ST_MFG_WARM] = 1
    signed = direction * vol
    alpha = cff[CFF_MFG_ALPHA]
    ema = alpha * signed + (1 - alpha) * fl[s, FL_MFG_EMA]
    fl[s, FL_MFG_EMA] = ema
    dev = signed - ema
    std_ema = alpha * (dev * dev) + (1 - alpha) * fl[s, FL_MFG_STD]
    fl[s, FL_MFG_STD] = std_ema
    std = max(math.sqrt(std_ema), cff[CFF_MFG_MIN_STD])
    fl[s, FL_MFG_Z] = abs(ema) / std


@njit(**BORROW)
def r47_on_gap(st, fl, g, pe_q, pe_dq, pe_cnt):
    n_sym = st.shape[0]
    for s in range(n_sym):
        st[s, ST_LAST_BID] = 0
        st[s, ST_LAST_ASK] = 0
        st[s, ST_TRK_B] = 0
        st[s, ST_TRK_S] = 0
        st[s, ST_PE_QLEN] = 0
        st[s, ST_PE_DQLEN] = 0
        st[s, ST_PE_DQHEAD] = 0
        st[s, ST_PE_WARM] = 0
        st[s, ST_MFG_COUNT] = 0
        st[s, ST_MFG_WARM] = 0
        fl[s, FL_PE_H] = 1.0
        fl[s, FL_MFG_EMA] = 0.0
        fl[s, FL_MFG_STD] = 1.0
        fl[s, FL_MFG_Z] = 0.0
        for k in range(PE_PATTERNS):
            pe_cnt[s, k] = 0
    g[G_QIW_B] = 0
    g[G_QIW_S] = 0


@njit(**BORROW, inline="always")
def r47_on_fill(st, s, side, qty):
    delta = qty if side == SIDE_BUY else -qty
    st[s, ST_POS] = (st[s, ST_POS] if st[s, ST_POS_SET] != 0 else 0) + delta
    st[s, ST_POS_SET] = 1
    if side == SIDE_BUY:
        st[s, ST_PEND_B] = max(0, st[s, ST_PEND_B] - qty)
    else:
        st[s, ST_PEND_S] = max(0, st[s, ST_PEND_S] - qty)
    if st[s, ST_PEND_B] == 0 and st[s, ST_PEND_S] == 0:
        st[s, ST_LAST_Q_NS] = 0


@njit(**BORROW, inline="always")
def r47_on_terminal(st, s, side, remaining):
    rem = max(0, remaining)
    if side == SIDE_BUY:
        st[s, ST_PEND_B] = max(0, st[s, ST_PEND_B] - rem)
    else:
        st[s, ST_PEND_S] = max(0, st[s, ST_PEND_S] - rem)


@njit(**BORROW, inline="always")
def r47_on_risk_feedback(st, s, side):
    if side == SIDE_BUY:
        st[s, ST_PEND_B] = max(0, st[s, ST_PEND_B] - 1)
    elif side == SIDE_SELL:
        st[s, ST_PEND_S] = max(0, st[s, ST_PEND_S] - 1)
