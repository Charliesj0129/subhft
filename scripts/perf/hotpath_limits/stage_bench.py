"""Per-stage cycles of the kernel's event path, on the same stream and state as e2e.py.

profile_event mirrors kernel.process_event step by step and reads the TSC
between steps (the glue is copied here; every step calls the tree's own
function, so the code measured is the code of --src). The stamps cost a few
cycles each and block some overlap, so the stage sum is a little above the
unstamped e2e service time; use e2e.py for the total and this for the split.

Also: journal_append (one record), order_gate.admit_new (one NEW), the
features service step (hotpath/features.py feature_process), the ring
put+take of one 256-byte row on one core.

Usage: python stage_bench.py --src <tree>/src [--profile stress] [--events 200000]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent

STAGES = ("clock", "lob", "r47_stats", "risk_emit", "feat_prep", "r47_features")


def build_profiler():
    from numba import njit

    from hft_platform.hotpath import kernel as K
    from hft_platform.hotpath._intrinsics import BORROW, rdtsc
    from hft_platform.hotpath.layout import (
        BOOK_MID_X2,
        BOOK_SPREAD,
        EV_ASK_PX,
        EV_ASK_QTY,
        EV_BID_PX,
        EV_BID_QTY,
        EV_CB_TSC,
        EV_INGEST_TSC,
        EV_KIND,
        EV_LOCAL_TS,
        EV_N_ASK,
        EV_N_BID,
        EV_SYM,
        KIND_BIDASK,
        KIND_TICK,
    )
    from hft_platform.hotpath.lob import STATS_EMIT, lob_apply
    from hft_platform.hotpath.r47 import (
        G_EVENTS,
        G_STALE_SKIP,
        QUALITY_PARTIAL,
        ST_CLS_ASK,
        ST_CLS_BID,
        ST_ENABLED,
        ST_FE_HAS_PREV,
        ST_FE_L1A,
        ST_FE_L1B,
        ST_FE_PPM,
        ST_FE_QNEXT,
        py_round_half_even,
        r47_on_features,
        r47_on_stats,
    )
    from hft_platform.hotpath.ring import HEAD, TAIL

    process_tick = K.process_tick
    is_stale = K.is_stale
    emit_intents_traced = K.emit_intents_traced
    clock_now = K.clock_now
    load_acquire = K.load_acquire
    CMD_RESERVE = K.CMD_RESERVE

    @njit(**BORROW)
    def profile_event(ev, books, imb, st, fl, pe_q, pe_dq, pe_cnt, pe_tab, g, cf, cff, ctl, rk, ib, cmds, cmd_cur, cmd_mask, clk, out):
        for j in range(8):
            out[j] = 0
        t0 = rdtsc()
        now_wall, now_mono = clock_now(ctl, clk)
        t1 = rdtsc()
        out[0] = t1 - t0
        s = ev[EV_SYM]
        kind = ev[EV_KIND]
        g[G_EVENTS] += 1
        if kind == KIND_TICK:
            process_tick(ev, books, imb, st, fl, g, cf, cff, s, now_wall)
            out[1] = rdtsc() - t1
            out[7] = 1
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
        r = lob_apply(books, imb, ev)
        t2 = rdtsc()
        out[1] = t2 - t1
        out[7] = 2
        if r != STATS_EMIT:
            return
        enabled = st[s, ST_ENABLED] != 0
        mid_x2 = books[s, BOOK_MID_X2]
        t3 = t2
        t4 = t2
        if enabled and cmd_mask + 1 - (cmd_cur[HEAD] - load_acquire(cmd_cur, TAIL)) < CMD_RESERVE:
            pass
        elif enabled:
            n = r47_on_stats(st, fl, g, cf, cff, s, mid_x2, books[s, BOOK_SPREAD], imb[s], now_wall, ib)
            t3 = rdtsc()
            out[2] = t3 - t2
            t4 = t3
            if n > 0:
                emit_intents_traced(n, ib, books, st, g, cf, ctl, rk, cmds, cmd_cur, cmd_mask, s, now_wall, now_mono, ev[EV_INGEST_TSC], ev[EV_CB_TSC], t2, t3, False)
                t4 = rdtsc()
                out[3] = t4 - t3
                out[7] = 3 + n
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
        t5 = rdtsc()
        out[4] = t5 - t4
        if enabled:
            if is_stale(cf, now_wall, ev[EV_LOCAL_TS]):
                g[G_STALE_SKIP] += 1
            else:
                r47_on_features(st, fl, g, cf, cff, pe_q, pe_dq, pe_cnt, pe_tab, s, l1b, l1a, ppm, qflags)
                out[5] = rdtsc() - t5

    @njit(**BORROW)
    def profile_batch(ring, ring_cur, ring_mask, fbr, fb_cur, fb_mask, books, imb, st, fl, pe_q, pe_dq, pe_cnt, pe_tab, g, cf, cff, ctl, rk, ib, cmds, cmd_cur, cmd_mask, clk, n_events, prof, base):
        # feedback first, as drain_timed does, untimed
        K.drain_timed(ring, ring_cur, ring_mask, fbr, fb_cur, fb_mask, books, imb, st, fl, pe_q, pe_dq, pe_cnt, pe_tab, g, cf, cff, ctl, rk, ib, cmds, cmd_cur, cmd_mask, clk, 0, ib, ib, -1, 0)
        tail = ring_cur[TAIL]
        for i in range(n_events):
            ev = ring[(tail + i) & ring_mask]
            profile_event(ev, books, imb, st, fl, pe_q, pe_dq, pe_cnt, pe_tab, g, cf, cff, ctl, rk, ib, cmds, cmd_cur, cmd_mask, clk, prof[base + i])
        ring_cur[TAIL] = tail + n_events
        return n_events

    return profile_batch


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--profile", default="stress")
    ap.add_argument("--events", type=int, default=200_000)
    ap.add_argument("--symbols", type=int, default=4)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--batch", type=int, default=256)
    ap.add_argument("--cpu", type=int, default=None)
    args = ap.parse_args()
    sys.path.insert(0, str(HERE))
    import winenv
    from e2e import build_stream, make_engine, publish_risk

    env = winenv.setup(args.cpu)
    sys.path.insert(0, args.src)
    from hft_platform.hotpath import layout as L
    from hft_platform.hotpath import risk as R
    from hft_platform.hotpath.ring import ring_put_many

    profile_batch = build_profiler()
    eng, _ = make_engine(args.symbols, args.profile)
    rows, dt, wall0 = build_stream(args.events, args.symbols, args.seed)
    wall, mono = wall0, 10**12
    eng.use_manual_clock(wall, mono)
    publish_risk(eng, wall, mono)
    for s_ in range(args.symbols):
        eng.push_feedback(L.FBK_SYMBOL_ENABLE, s_, 0, 0, 0, 0, 1, 0, 0)
        eng.push_feedback(L.FBK_R47_POSITION, s_, 0, 0, 0, 0, 0, 0, 0)
    rng = np.random.default_rng(args.seed + 1)
    working = [[0, 0] for _ in range(args.symbols)]
    prof = np.zeros((args.events, 8), dtype=np.int64)
    a = eng._args()
    done = 0
    h = hashlib.sha256()
    for b0 in range(0, args.events, args.batch):
        chunk = rows[b0 : b0 + args.batch]
        wall += int(dt[b0 : b0 + args.batch].sum())
        mono += int(dt[b0 : b0 + args.batch].sum())
        eng.set_clock(wall, mono)
        eng.ctl[R.K_PUBLISH_MONO] = mono
        assert ring_put_many(eng.events.slots, eng.events.cursors, eng.events.mask, chunk) == len(chunk)
        profile_batch(*a, len(chunk), prof, done)
        done += len(chunk)
        cur = eng.cmds.cursors
        tail, head = int(cur[16]), int(cur[0])
        for i in range(tail, head):
            r = eng.cmds.slots[i & eng.cmds.mask]
            h.update(r[:11].tobytes())
            kind, s, side, qty = int(r[L.CMD_KIND]), int(r[L.CMD_SYM]), int(r[L.CMD_SIDE]), int(r[L.CMD_QTY])
            if kind == L.OP_NEW:
                u = rng.random()
                if u < 0.2:
                    eng.push_feedback(L.FBK_FILL, s, side, qty, 0, 0, 0, 0, done)
                    eng.push_feedback(L.FBK_TERMINAL, s, side, 0, 0, 0, 0, 0, done)
                elif u < 0.4:
                    eng.push_feedback(L.FBK_TERMINAL, s, side, 0, qty, 0, 0, 0, done)
                else:
                    working[s][side] += qty
                    eng.push_feedback(L.FBK_TRACKED, s, 0, 0, 0, 0, int(working[s][0] > 0), int(working[s][1] > 0), done)
            elif kind in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE) and working[s][side]:
                eng.push_feedback(L.FBK_TERMINAL, s, side, 0, working[s][side], 0, 0, 0, done)
                working[s][side] = 0
                eng.push_feedback(L.FBK_TRACKED, s, 0, 0, 0, 0, int(working[s][0] > 0), int(working[s][1] > 0), done)
        cur[16] = head
    warm = prof[args.events // 10 :]
    res = {"src": args.src, "profile": args.profile, "digest": h.hexdigest(), "env": env}
    cls = warm[:, 7]
    groups = {"tick": cls == 1, "bidask_no_intent": cls == 2, "bidask_with_intent": cls >= 4}
    for gname, m in groups.items():
        sub = warm[m]
        d = {"n": int(m.sum())}
        for j, name in enumerate(STAGES):
            col = sub[:, j]
            col = col[col > 0]
            if len(col):
                q = np.percentile(col, [50, 99, 99.9])
                d[name] = {"p50": float(q[0]), "p99": float(q[1]), "p999": float(q[2]), "mean": float(col.mean())}
        res[gname] = d
    print(json.dumps(res))


if __name__ == "__main__":
    main()
