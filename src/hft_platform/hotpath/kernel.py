"""Tick-to-command kernel: one event slot in, zero or more command records out.

Per BidAsk the order is the Python pipeline's: trade-classifier quote update
(normalizer), LOB update, R47 on_stats on the fresh stats, risk + command for
each NEW, then the feature update and R47 on_features (so stats N sees the
features of N-1, as the bus delivers them). Per Tick: classify, LOB
update_tick, R47 on_tick. Feedback records (fills, terminals, risk feedback,
gaps, positions) are applied before the next market event.
"""

from __future__ import annotations

from numba import njit

from hft_platform.hotpath._intrinsics import (
    BORROW,
    cpu_relax,
    fence_acquire,
    fence_release,
    load_acquire,
    prefetch,
    rdtsc,
    store_release,
)
from hft_platform.hotpath.layout import (
    BOOK_MID_X2,
    BOOK_SPREAD,
    CMD_AUX0,
    CMD_AUX1,
    CMD_CB_TSC,
    CMD_CMD_ID,
    CMD_CREATED_NS,
    CMD_DEADLINE_MONO,
    CMD_DECISION_PRICE,
    CMD_DONE_TSC,
    CMD_INGEST_TSC,
    CMD_INTENT_ID,
    CMD_KIND,
    CMD_PRICE,
    CMD_QTY,
    CMD_R47_T0,
    CMD_R47_T1,
    CMD_REASON,
    CMD_SG_STATE,
    CMD_SIDE,
    CMD_SYM,
    CMD_T0_TSC,
    CMD_TAKE_TSC,
    EV_ASK_PX,
    EV_ASK_QTY,
    EV_BID_PX,
    EV_BID_QTY,
    EV_CB_TSC,
    EV_INGEST_TSC,
    EV_KIND,
    EV_LAST_PX,
    EV_LAST_QTY,
    EV_LOCAL_TS,
    EV_N_ASK,
    EV_N_BID,
    EV_SOURCE_SEQ,
    EV_SYM,
    FB_AFTER_EVENT,
    FB_FLAGS,
    FB_KIND,
    FB_QTY,
    FB_REMAINING,
    FB_SIDE,
    FB_SYM,
    FB_V0,
    FB_V1,
    FBF_SIDE_NONE,
    FBF_SKIP_DECREMENT,
    FBF_WAS_APPROVED,
    FBK_CTX_POS,
    FBK_FEATURE_FLAGS,
    FBK_FILL,
    FBK_GAP,
    FBK_NET_POS,
    FBK_RISK_FEEDBACK,
    FBK_SYMBOL_ENABLE,
    FBK_TERMINAL,
    FBK_TRACKED,
    KIND_BIDASK,
    KIND_TICK,
    OP_CANCEL_SIDE,
    OP_CANCEL_SIDE_STALE,
    OP_NEW,
    OP_REJECT,
    OP_SLOW_INTENT,
    QUALITY_STATE_RESET,
)
from hft_platform.hotpath.lob import STATS_EMIT, lob_apply
from hft_platform.hotpath.r47 import (
    CF_CLS_ENABLED,
    CF_STALE_EVENT_NS,
    CF_TTL_NS,
    G_CMD_FULL,
    G_CMD_ID,
    G_EVENTS,
    G_FAULT,
    G_INTENT_SEQ,
    G_REJECT,
    G_SLOW,
    G_STALE_SKIP,
    IB_KIND,
    IB_PRICE,
    IB_QTY,
    IB_SIDE,
    IBK_CANCEL,
    IBK_CANCEL_STALE,
    IBK_NEW,
    QUALITY_PARTIAL,
    ST_CLS_ASK,
    ST_CLS_BID,
    ST_CLS_PREV,
    ST_CTX_POS,
    ST_ENABLED,
    ST_FE_HAS_PREV,
    ST_FE_L1A,
    ST_FE_L1B,
    ST_FE_PPM,
    ST_FE_QNEXT,
    ST_LAST_ASK,
    ST_LAST_BID,
    ST_LAST_Q_NS,
    ST_PEND_B,
    ST_PEND_S,
    ST_POS,
    ST_POS_SET,
    ST_TRK_B,
    ST_TRK_S,
    py_round_half_even,
    r47_on_features,
    r47_on_fill,
    r47_on_gap,
    r47_on_risk_feedback,
    r47_on_stats,
    r47_on_terminal,
    r47_on_tick,
)
from hft_platform.hotpath.ring import HEAD, TAIL
from hft_platform.hotpath.risk import (
    K_BATCH,
    K_CLK_SEQ,
    K_CLOCK_MODE,
    K_CMD_ID_BASE,
    K_FAULT_ACK,
    K_INGRESS_FAULT,
    K_INTENT_ID_BASE,
    K_JOURNAL_FULL,
    K_LAST_NEW_CMD,
    K_MONO0,
    K_NOW_MONO,
    K_NOW_WALL,
    K_SG_STATE,
    K_STOP,
    K_TRADING_ENABLED,
    K_TSC0,
    K_WALL0,
    R_CMD_RING_FULL,
    R_FAULTED,
    R_JOURNAL_FULL,
    R_OK,
    RK_NET,
    SLOW_FIRST,
    SLOW_LAST,
    p5_post_approve_code,
    risk_decide_new,
)

CLK_NS_PER_TICK = 0


@njit(**BORROW, inline="always")
def request_event(ev):
    """Start the four cache misses of an event row together; the producer's core wrote it last. A hint only."""
    prefetch(ev, 0, 0)
    prefetch(ev, 8, 0)
    prefetch(ev, 16, 0)
    prefetch(ev, 24, 0)


@njit(**BORROW, inline="always")
def own_command(cmd):
    """Take the next command row for writing; the consumer's core read it last. A hint only."""
    prefetch(cmd, 0, 1)
    prefetch(cmd, 8, 1)
    prefetch(cmd, 16, 1)


@njit(**BORROW, inline="always")
def classify(st, s, price):
    bb = st[s, ST_CLS_BID]
    ba = st[s, ST_CLS_ASK]
    if bb == 0 and ba == 0:
        return 0
    if bb > 0 and ba > 0 and bb > ba:
        return 0
    if price >= ba and ba > 0:
        st[s, ST_CLS_PREV] = 1
        return 1
    if price <= bb and bb > 0:
        st[s, ST_CLS_PREV] = -1
        return -1
    mid_x2 = bb + ba
    t_x2 = price * 2
    if t_x2 > mid_x2:
        st[s, ST_CLS_PREV] = 1
        return 1
    if t_x2 < mid_x2:
        st[s, ST_CLS_PREV] = -1
        return -1
    return st[s, ST_CLS_PREV]


@njit(**BORROW, inline="always")
def write_cmd_traced(
    cmds,
    cmd_cur,
    cmd_mask,
    g,
    kind,
    s,
    side,
    price,
    qty,
    intent_id,
    cmd_id,
    created,
    deadline,
    sg,
    dprice,
    tsc_in,
    reason,
    aux0,
    aux1,
    t0,
    cb,
    r47_t0,
    r47_t1,
):
    """Publish one command row with every producer stamp: t0 (intent start), cb and r47_t0/r47_t1 (0 = unstamped).

    CMD_DONE_TSC (t1) is read here, just before the release store. Every producer word is written on every
    publish, so a reused slot never carries a previous row's stamp.
    """
    head = cmd_cur[HEAD]
    if head - load_acquire(cmd_cur, TAIL) > cmd_mask:
        g[G_CMD_FULL] += 1
        return False
    row = cmds[head & cmd_mask]
    row[CMD_KIND] = kind
    row[CMD_SYM] = s
    row[CMD_SIDE] = side
    row[CMD_PRICE] = price
    row[CMD_QTY] = qty
    row[CMD_INTENT_ID] = intent_id
    row[CMD_CMD_ID] = cmd_id
    row[CMD_CREATED_NS] = created
    row[CMD_DEADLINE_MONO] = deadline
    row[CMD_SG_STATE] = sg
    row[CMD_DECISION_PRICE] = dprice
    row[CMD_INGEST_TSC] = tsc_in
    row[CMD_REASON] = reason
    row[CMD_AUX0] = aux0
    row[CMD_AUX1] = aux1
    row[CMD_T0_TSC] = t0
    row[CMD_CB_TSC] = cb
    row[CMD_R47_T0] = r47_t0
    row[CMD_R47_T1] = r47_t1
    row[CMD_DONE_TSC] = rdtsc()
    store_release(cmd_cur, HEAD, head + 1)
    return True


@njit(**BORROW, inline="always")
def write_cmd_stamped(
    cmds,
    cmd_cur,
    cmd_mask,
    g,
    kind,
    s,
    side,
    price,
    qty,
    intent_id,
    cmd_id,
    created,
    deadline,
    sg,
    dprice,
    tsc_in,
    reason,
    aux0,
    aux1,
    t0,
):
    """Publish one command row: t0 is the caller's intent-start stamp, CMD_DONE_TSC is read here (t1).

    The callback and R47 stamps stay 0 (not stamped).
    """
    return write_cmd_traced(
        cmds,
        cmd_cur,
        cmd_mask,
        g,
        kind,
        s,
        side,
        price,
        qty,
        intent_id,
        cmd_id,
        created,
        deadline,
        sg,
        dprice,
        tsc_in,
        reason,
        aux0,
        aux1,
        t0,
        0,
        0,
        0,
    )


@njit(**BORROW, inline="always")
def write_cmd(
    cmds,
    cmd_cur,
    cmd_mask,
    g,
    kind,
    s,
    side,
    price,
    qty,
    intent_id,
    cmd_id,
    created,
    deadline,
    sg,
    dprice,
    tsc_in,
    reason,
    aux0,
    aux1,
):
    """Publish one command row for a writer that has no intent loop: CMD_T0_TSC stays 0 (not stamped)."""
    return write_cmd_stamped(
        cmds,
        cmd_cur,
        cmd_mask,
        g,
        kind,
        s,
        side,
        price,
        qty,
        intent_id,
        cmd_id,
        created,
        deadline,
        sg,
        dprice,
        tsc_in,
        reason,
        aux0,
        aux1,
        0,
    )


@njit(**BORROW)
def take_cmd(cmd_slots, cursors, mask, out_row):
    """Consume one published command: copy it into out_row, stamp CMD_TAKE_TSC, release the slot.

    Returns the ring sequence number taken, -1 when nothing is published, or -2
    when out_row (or the slot) cannot hold a stamped row; the slot stays
    published in both of those cases. The head is read with an acquire load and
    the slot is released with a release store only after the copy, so a row is
    never read before the producer finished writing it, never handed out twice,
    and never overwritten while it is being copied. The stamp goes into out_row
    only: the consumer does not write the producer's slot. Holds no GIL.
    """
    tail = cursors[TAIL]
    if load_acquire(cursors, HEAD) <= tail:
        return -1
    take = rdtsc()
    row = cmd_slots[tail & mask]
    width = row.shape[0]
    if width <= CMD_TAKE_TSC or out_row.shape[0] < width:
        return -2
    for j in range(width):
        out_row[j] = row[j]
    out_row[CMD_TAKE_TSC] = take
    store_release(cursors, TAIL, tail + 1)
    return tail


@njit(**BORROW, inline="always")
def raise_fault(g):
    """Latch the kernel's sticky fault: one more unacknowledged fault in g[G_FAULT]."""
    store_release(g, G_FAULT, g[G_FAULT] + 1)


@njit(**BORROW, inline="always")
def is_faulted(g, ctl):
    """True while a fault the control plane has not acknowledged (K_FAULT_ACK) is latched."""
    return load_acquire(ctl, K_INGRESS_FAULT) != 0 or g[G_FAULT] != load_acquire(ctl, K_FAULT_ACK)


@njit(**BORROW, inline="always")
def _new_fault_code(g, ctl):
    if is_faulted(g, ctl):
        return R_FAULTED
    if load_acquire(ctl, K_JOURNAL_FULL) != 0:
        return R_JOURNAL_FULL
    return R_OK


@njit(**BORROW)
def acknowledge_fault(ctl, g):
    """Control plane: acknowledge every fault latched so far and return the count.

    The kernel thread is the only writer of g[G_FAULT] and the control plane
    the only writer of ctl[K_FAULT_ACK], so a fault latched after this read
    keeps NEW disabled; a stale read can only leave NEW disabled.
    """
    seen = load_acquire(g, G_FAULT)
    store_release(ctl, K_FAULT_ACK, seen)
    return seen


@njit(**BORROW, inline="always")
def emit_intents_traced(
    n,
    ib,
    books,
    st,
    g,
    cf,
    ctl,
    rk,
    cmds,
    cmd_cur,
    cmd_mask,
    s,
    now_wall,
    now_mono,
    tsc_in,
    cb,
    r47_t0,
    r47_t1,
    capture=False,
):
    """Risk-check and publish the n intent rows of one R47 decision.

    cb is the event's broker-callback stamp and r47_t0/r47_t1 bracket the R47
    call that produced the rows; every row of the decision carries all three
    (0 = unstamped).

    Command space for all n rows is checked first; a shortfall, or any row
    that still cannot be written, latches the sticky fault (raise_fault), so
    no intent leaves the kernel silently. While a fault is latched every NEW
    is rejected with R_FAULTED (pending released as for any reject) and
    cancels keep flowing. While the ledger journal reports full
    (ctl[K_JOURNAL_FULL], published by HotpathJournal.attach_full_flag) every
    NEW is rejected with R_JOURNAL_FULL the same way; cancels keep flowing.

    An approved NEW is checked once more for a position conflict and a HALT raised
    since its decision. Each published NEW leaves its id in ctl[K_LAST_NEW_CMD]: until
    the dispatch side reports it settled (K_CLOSE_ACK), no closing order passes a
    HALT or reduce-only (p5_close_hold), because the published room does not count it.
    """
    mid_x2 = books[s, BOOK_MID_X2]
    dprice = mid_x2 // 2 if mid_x2 > 0 else 0
    if cmd_mask + 1 - (cmd_cur[HEAD] - load_acquire(cmd_cur, TAIL)) < n:
        raise_fault(g)
    for k in range(n):
        t0 = rdtsc()
        kind = ib[k, IB_KIND]
        side = ib[k, IB_SIDE]
        if kind == IBK_CANCEL or kind == IBK_CANCEL_STALE:
            op = OP_CANCEL_SIDE_STALE if kind == IBK_CANCEL_STALE else OP_CANCEL_SIDE
            if not write_cmd_traced(
                cmds,
                cmd_cur,
                cmd_mask,
                g,
                op,
                s,
                side,
                0,
                0,
                0,
                0,
                now_wall,
                0,
                ctl[K_SG_STATE],
                dprice,
                tsc_in,
                0,
                0,
                0,
                t0,
                cb,
                r47_t0,
                r47_t1,
            ):
                raise_fault(g)
            continue
        if kind != IBK_NEW or (capture and load_acquire(ctl, K_TRADING_ENABLED) == 0):
            continue
        price = ib[k, IB_PRICE]
        qty = ib[k, IB_QTY]
        g[G_INTENT_SEQ] += 1
        intent_id = ctl[K_INTENT_ID_BASE] + g[G_INTENT_SEQ]
        code, aux0, aux1 = _new_fault_code(g, ctl), 0, 0
        if code == R_OK:
            code, aux0, aux1 = risk_decide_new(ctl, rk, s, side, price, qty, now_wall, now_mono, 0, 0)
        if SLOW_FIRST <= code <= SLOW_LAST:
            g[G_SLOW] += 1
            if not write_cmd_traced(
                cmds,
                cmd_cur,
                cmd_mask,
                g,
                OP_SLOW_INTENT,
                s,
                side,
                price,
                qty,
                intent_id,
                0,
                now_wall,
                0,
                ctl[K_SG_STATE],
                dprice,
                tsc_in,
                code,
                aux0,
                aux1,
                t0,
                cb,
                r47_t0,
                r47_t1,
            ):
                raise_fault(g)
                r47_on_risk_feedback(st, s, side)
            continue
        if code == R_OK:
            g[G_CMD_ID] += 1
            cmd_id = ctl[K_CMD_ID_BASE] + g[G_CMD_ID]
            sg = ctl[K_SG_STATE]
            code = _new_fault_code(g, ctl)
            if code == R_OK:
                code = p5_post_approve_code(ctl, rk, s, side, qty, sg)
            if code == R_OK:
                deadline = now_mono + cf[CF_TTL_NS]
                if write_cmd_traced(
                    cmds,
                    cmd_cur,
                    cmd_mask,
                    g,
                    OP_NEW,
                    s,
                    side,
                    price,
                    qty,
                    intent_id,
                    cmd_id,
                    now_wall,
                    deadline,
                    sg,
                    dprice,
                    tsc_in,
                    0,
                    0,
                    0,
                    t0,
                    cb,
                    r47_t0,
                    r47_t1,
                ):
                    ctl[K_LAST_NEW_CMD] = cmd_id
                    continue
                code = R_CMD_RING_FULL
        g[G_REJECT] += 1
        r47_on_risk_feedback(st, s, side)
        if not write_cmd_traced(
            cmds,
            cmd_cur,
            cmd_mask,
            g,
            OP_REJECT,
            s,
            side,
            price,
            qty,
            intent_id,
            0,
            now_wall,
            0,
            ctl[K_SG_STATE],
            dprice,
            tsc_in,
            code,
            aux0,
            aux1,
            t0,
            cb,
            r47_t0,
            r47_t1,
        ):
            raise_fault(g)


@njit(**BORROW, inline="always")
def emit_intents(n, ib, books, st, g, cf, ctl, rk, cmds, cmd_cur, cmd_mask, s, now_wall, now_mono, tsc_in):
    """emit_intents_traced without the callback and R47 stamps (both stay 0)."""
    emit_intents_traced(
        n, ib, books, st, g, cf, ctl, rk, cmds, cmd_cur, cmd_mask, s, now_wall, now_mono, tsc_in, 0, 0, 0
    )


CMD_RESERVE = 8


@njit(**BORROW, inline="always")
def is_stale(cf, now_wall, local_ts):
    if local_ts <= 0:
        return False
    return now_wall - local_ts > cf[CF_STALE_EVENT_NS]


@njit(**BORROW, inline="always")
def process_tick(ev, books, imb, st, fl, g, cf, cff, s, now_wall):
    direction = 0
    if ev[EV_N_ASK] == 1:
        direction = ev[EV_N_BID]
    elif cf[CF_CLS_ENABLED] != 0:
        direction = classify(st, s, ev[EV_LAST_PX])
    lob_apply(books, imb, ev)
    if st[s, ST_ENABLED] != 0:
        if is_stale(cf, now_wall, ev[EV_LOCAL_TS]):
            g[G_STALE_SKIP] += 1
        else:
            r47_on_tick(st, fl, cff, s, direction, ev[EV_LAST_QTY])


@njit(**BORROW, inline="always")
def capture_decisions(ev, s, n, ib, decisions, decision_cur, decision_mask, g, ctl):
    dh = decision_cur[HEAD]
    if dh - load_acquire(decision_cur, TAIL) + n + 1 > decision_mask + 1:
        raise_fault(g)
        store_release(ctl, K_TRADING_ENABLED, 0)
    else:
        for j in range(n + 1):
            row = decisions[(dh + j) & decision_mask]
            row[0] = ev[EV_SOURCE_SEQ]
            row[1] = s
            row[2] = ib[j, IB_KIND] if j < n else 0
            row[3] = ib[j, IB_SIDE] if j < n else 0
            row[4] = ib[j, IB_PRICE] if j < n else 0
            row[5] = ib[j, IB_QTY] if j < n else 0
        store_release(decision_cur, HEAD, dh + n + 1)


@njit(**BORROW, forceinline=True)
def process_event(
    ev,
    books,
    imb,
    st,
    fl,
    pe_q,
    pe_dq,
    pe_cnt,
    pe_tab,
    g,
    cf,
    cff,
    ctl,
    rk,
    ib,
    cmds,
    cmd_cur,
    cmd_mask,
    now_wall,
    now_mono,
    decisions=None,
    decision_cur=None,
    decision_mask=-1,
):
    s = ev[EV_SYM]
    kind = ev[EV_KIND]
    g[G_EVENTS] += 1
    if kind == KIND_TICK:
        process_tick(ev, books, imb, st, fl, g, cf, cff, s, now_wall)
        return
    if kind != KIND_BIDASK:
        return
    nb = ev[EV_N_BID]
    na = ev[EV_N_ASK]
    if nb > 0 and na > 0:
        bb = ev[EV_BID_PX]
        ba = ev[EV_ASK_PX]
        if bb > 0 and ba > 0:
            st[s, ST_CLS_BID] = bb
            st[s, ST_CLS_ASK] = ba
    if lob_apply(books, imb, ev) != STATS_EMIT:
        return
    enabled = st[s, ST_ENABLED] != 0
    mid_x2 = books[s, BOOK_MID_X2]
    if enabled and cmd_mask + 1 - (cmd_cur[HEAD] - load_acquire(cmd_cur, TAIL)) < CMD_RESERVE:
        g[G_CMD_FULL] += 1
    elif enabled:
        r47_t0 = rdtsc()
        n = r47_on_stats(st, fl, g, cf, cff, s, mid_x2, books[s, BOOK_SPREAD], imb[s], now_wall, ib)
        r47_t1 = rdtsc()
        if decisions is not None:
            capture_decisions(ev, s, n, ib, decisions, decision_cur, decision_mask, g, ctl)
        if n > 0:
            emit_intents_traced(
                n,
                ib,
                books,
                st,
                g,
                cf,
                ctl,
                rk,
                cmds,
                cmd_cur,
                cmd_mask,
                s,
                now_wall,
                now_mono,
                ev[EV_INGEST_TSC],
                ev[EV_CB_TSC],
                r47_t0,
                r47_t1,
                decisions is not None,
            )
    if mid_x2 == 0:
        if st[s, ST_FE_HAS_PREV] == 0:
            return
        qflags = st[s, ST_FE_QNEXT] | QUALITY_PARTIAL
        st[s, ST_FE_QNEXT] = 0
        l1b = st[s, ST_FE_L1B]
        l1a = st[s, ST_FE_L1A]
        ppm = st[s, ST_FE_PPM]
    else:
        l1b = ev[EV_BID_QTY] if nb > 0 else 0
        l1a = ev[EV_ASK_QTY] if na > 0 else 0
        total = l1b + l1a
        ppm = py_round_half_even(((l1b - l1a) * 1_000_000.0) / float(total)) if total > 0 else 0
        qflags = st[s, ST_FE_QNEXT]
        st[s, ST_FE_QNEXT] = 0
        st[s, ST_FE_HAS_PREV] = 1
        st[s, ST_FE_L1B] = l1b
        st[s, ST_FE_L1A] = l1a
        st[s, ST_FE_PPM] = ppm
    if enabled:
        if is_stale(cf, now_wall, ev[EV_LOCAL_TS]):
            g[G_STALE_SKIP] += 1
        else:
            r47_on_features(st, fl, g, cf, cff, pe_q, pe_dq, pe_cnt, pe_tab, s, l1b, l1a, ppm, qflags)


@njit(**BORROW, inline="always")
def apply_feedback(fb, st, fl, g, pe_q, pe_dq, pe_cnt, rk):
    kind = fb[FB_KIND]
    s = fb[FB_SYM]
    flags = fb[FB_FLAGS]
    if kind == FBK_FILL:
        r47_on_fill(st, s, fb[FB_SIDE], fb[FB_QTY])
    elif kind == FBK_TERMINAL:
        if flags & FBF_SKIP_DECREMENT == 0:
            r47_on_terminal(st, s, fb[FB_SIDE], fb[FB_REMAINING])
    elif kind == FBK_RISK_FEEDBACK:
        if flags & (FBF_WAS_APPROVED | FBF_SIDE_NONE) == 0:
            r47_on_risk_feedback(st, s, fb[FB_SIDE])
    elif kind == FBK_GAP:
        r47_on_gap(st, fl, g, pe_q, pe_dq, pe_cnt)
    elif kind == FBK_CTX_POS:
        st[s, ST_CTX_POS] = fb[FB_V0]
    elif kind == FBK_TRACKED:
        st[s, ST_TRK_B] = fb[FB_V0]
        st[s, ST_TRK_S] = fb[FB_V1]
    elif kind == FBK_SYMBOL_ENABLE:
        st[s, ST_ENABLED] = fb[FB_V0]
    elif kind == FBK_NET_POS:
        rk[s, RK_NET] = fb[FB_V0]
    elif kind == FBK_FEATURE_FLAGS:
        lo = 0 if s < 0 else s
        hi = st.shape[0] if s < 0 else s + 1
        for k in range(lo, hi):
            if s >= 0 or st[k, ST_FE_HAS_PREV] != 0:
                st[k, ST_FE_QNEXT] |= fb[FB_V0]
                if fb[FB_V0] & QUALITY_STATE_RESET:
                    st[k, ST_FE_HAS_PREV] = 0
    else:
        apply_reseed_feedback(fb, st)


@njit(**BORROW, inline="always")
def apply_reseed_feedback(fb, st):
    s = fb[FB_SYM]
    kind = fb[FB_KIND]
    if kind == 10:
        st[s, ST_POS] = fb[FB_V0]
        st[s, ST_POS_SET] = 1
    elif kind == 11:
        st[s, ST_PEND_B] = fb[FB_V0]
        st[s, ST_PEND_S] = fb[FB_V1]
    elif kind == 12:
        st[s, ST_LAST_BID] = fb[FB_V0]
        st[s, ST_LAST_ASK] = fb[FB_V1]
    elif kind == 13:
        st[s, ST_LAST_Q_NS] = fb[FB_V0]


@njit(**BORROW, inline="always")
def clock_now(ctl, clk):
    if ctl[K_CLOCK_MODE] != 0:
        return ctl[K_NOW_WALL], ctl[K_NOW_MONO]
    while True:
        seq = load_acquire(ctl, K_CLK_SEQ)
        if seq & 1:
            cpu_relax()
            continue
        tsc0 = ctl[K_TSC0]
        wall0 = ctl[K_WALL0]
        mono0 = ctl[K_MONO0]
        rate = clk[CLK_NS_PER_TICK]
        fence_acquire()
        if load_acquire(ctl, K_CLK_SEQ) == seq:
            break
    d = int(float(rdtsc() - tsc0) * rate)
    return wall0 + d, mono0 + d


@njit(**BORROW, inline="always")
def clock_at(ctl, clk, tsc):
    """clock_now for a TSC value the caller already read: the same anchor and rate, no second rdtsc.

    drain_timed reads the TSC once per event for its service stamp; an rdtsc costs about 30 cycles
    on the P core, so reading it again inside clock_now a few cycles later only costs time.
    """
    if ctl[K_CLOCK_MODE] != 0:
        return ctl[K_NOW_WALL], ctl[K_NOW_MONO]
    while True:
        seq = load_acquire(ctl, K_CLK_SEQ)
        if seq & 1:
            cpu_relax()
            continue
        tsc0 = ctl[K_TSC0]
        wall0 = ctl[K_WALL0]
        mono0 = ctl[K_MONO0]
        rate = clk[CLK_NS_PER_TICK]
        fence_acquire()
        if load_acquire(ctl, K_CLK_SEQ) == seq:
            break
    d = int(float(tsc - tsc0) * rate)
    return wall0 + d, mono0 + d


@njit(**BORROW)
def clock_reanchor(ctl, clk, tsc, wall, mono, rate):
    seq = ctl[K_CLK_SEQ]
    store_release(ctl, K_CLK_SEQ, seq + 1)
    fence_release()
    ctl[K_TSC0] = tsc
    ctl[K_WALL0] = wall
    ctl[K_MONO0] = mono
    clk[CLK_NS_PER_TICK] = rate
    store_release(ctl, K_CLK_SEQ, seq + 2)


@njit(**BORROW)
def drain(
    ring,
    ring_cur,
    ring_mask,
    fbr,
    fb_cur,
    fb_mask,
    books,
    imb,
    st,
    fl,
    pe_q,
    pe_dq,
    pe_cnt,
    pe_tab,
    g,
    cf,
    cff,
    ctl,
    rk,
    ib,
    cmds,
    cmd_cur,
    cmd_mask,
    clk,
    max_events,
    max_feedback=1 << 30,
    decisions=None,
    decision_cur=None,
    decision_mask=-1,
):
    return drain_timed(
        ring,
        ring_cur,
        ring_mask,
        fbr,
        fb_cur,
        fb_mask,
        books,
        imb,
        st,
        fl,
        pe_q,
        pe_dq,
        pe_cnt,
        pe_tab,
        g,
        cf,
        cff,
        ctl,
        rk,
        ib,
        cmds,
        cmd_cur,
        cmd_mask,
        clk,
        max_events,
        ib,
        ib,
        -1,
        0,
        max_feedback,
        decisions,
        decision_cur,
        decision_mask,
    )


@njit(**BORROW)
def drain_timed(
    ring,
    ring_cur,
    ring_mask,
    fbr,
    fb_cur,
    fb_mask,
    books,
    imb,
    st,
    fl,
    pe_q,
    pe_dq,
    pe_cnt,
    pe_tab,
    g,
    cf,
    cff,
    ctl,
    rk,
    ib,
    cmds,
    cmd_cur,
    cmd_mask,
    clk,
    max_events,
    lat,
    svc,
    lat_mask,
    seq0,
    max_feedback=1 << 30,
    decisions=None,
    decision_cur=None,
    decision_mask=-1,
):
    done = 0
    feedback_done = 0
    tail = ring_cur[TAIL]
    head = load_acquire(ring_cur, HEAD)
    while done < max_events and tail < head:
        ftail = fb_cur[TAIL]
        fhead = load_acquire(fb_cur, HEAD)
        if ftail < fhead:
            while ftail < fhead and feedback_done < max_feedback:
                if fbr[ftail & fb_mask, FB_AFTER_EVENT] > tail:
                    break
                apply_feedback(fbr[ftail & fb_mask], st, fl, g, pe_q, pe_dq, pe_cnt, rk)
                ftail += 1
                feedback_done += 1
            store_release(fb_cur, TAIL, ftail)
            if ftail < fhead and feedback_done >= max_feedback:
                return done
        ev = ring[tail & ring_mask]
        request_event(ev)
        own_command(cmds[cmd_cur[HEAD] & cmd_mask])
        t0 = rdtsc()
        now_wall, now_mono = clock_at(ctl, clk, t0)
        process_event(
            ev,
            books,
            imb,
            st,
            fl,
            pe_q,
            pe_dq,
            pe_cnt,
            pe_tab,
            g,
            cf,
            cff,
            ctl,
            rk,
            ib,
            cmds,
            cmd_cur,
            cmd_mask,
            now_wall,
            now_mono,
            decisions,
            decision_cur,
            decision_mask,
        )
        if lat_mask >= 0:
            t1 = rdtsc()
            k = (seq0 + done) & lat_mask
            lat[k] = t1 - ev[EV_INGEST_TSC]
            svc[k] = t1 - t0
        tail += 1
        done += 1
        store_release(ring_cur, TAIL, tail)
    ftail = fb_cur[TAIL]
    fhead = load_acquire(fb_cur, HEAD)
    if ftail < fhead:
        while ftail < fhead and feedback_done < max_feedback:
            if fbr[ftail & fb_mask, FB_AFTER_EVENT] > tail:
                break
            apply_feedback(fbr[ftail & fb_mask], st, fl, g, pe_q, pe_dq, pe_cnt, rk)
            ftail += 1
            feedback_done += 1
        store_release(fb_cur, TAIL, ftail)
    return done


@njit(**BORROW)
def hot_loop(
    ring,
    ring_cur,
    ring_mask,
    fbr,
    fb_cur,
    fb_mask,
    books,
    imb,
    st,
    fl,
    pe_q,
    pe_dq,
    pe_cnt,
    pe_tab,
    g,
    cf,
    cff,
    ctl,
    rk,
    ib,
    cmds,
    cmd_cur,
    cmd_mask,
    clk,
    lat,
    svc,
    lat_mask,
    decisions=None,
    decision_cur=None,
    decision_mask=-1,
):
    total = 0
    batch = ctl[K_BATCH] if ctl[K_BATCH] > 0 else 256
    while load_acquire(ctl, K_STOP) == 0:
        tail = ring_cur[TAIL]
        if load_acquire(ring_cur, HEAD) == tail:
            ftail = fb_cur[TAIL]
            if load_acquire(fb_cur, HEAD) != ftail:
                drain_timed(
                    ring,
                    ring_cur,
                    ring_mask,
                    fbr,
                    fb_cur,
                    fb_mask,
                    books,
                    imb,
                    st,
                    fl,
                    pe_q,
                    pe_dq,
                    pe_cnt,
                    pe_tab,
                    g,
                    cf,
                    cff,
                    ctl,
                    rk,
                    ib,
                    cmds,
                    cmd_cur,
                    cmd_mask,
                    clk,
                    0,
                    lat,
                    svc,
                    lat_mask,
                    total,
                    1 << 30,
                    decisions,
                    decision_cur,
                    decision_mask,
                )
            cpu_relax()
            continue
        total += drain_timed(
            ring,
            ring_cur,
            ring_mask,
            fbr,
            fb_cur,
            fb_mask,
            books,
            imb,
            st,
            fl,
            pe_q,
            pe_dq,
            pe_cnt,
            pe_tab,
            g,
            cf,
            cff,
            ctl,
            rk,
            ib,
            cmds,
            cmd_cur,
            cmd_mask,
            clk,
            batch,
            lat,
            svc,
            lat_mask,
            total,
            1 << 30,
            decisions,
            decision_cur,
            decision_mask,
        )
    return total
