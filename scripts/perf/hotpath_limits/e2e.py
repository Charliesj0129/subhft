"""End-to-end kernel run over a seeded synthetic stream: per-event cycles plus an output digest.

The same script runs against any source tree (--src), so the base commit and a
candidate are compared on identical input: the digest covers every command row
the kernel published (minus its TSC stamps) in order, and the final state
arrays, so equal digests mean byte-identical decisions and state.

Stream: S symbols, each a random-walk TAIFEX-like book with 0-5 levels a side
(a level count of 0 on a side, crossed and locked books included), about one
Tick per three updates, the manual clock advancing 20 us - 3 ms per event.
After each batch the consumer takes the commands and answers each NEW with a
fill or a terminal, seeded, so R47 keeps quoting instead of saturating.

Profiles:
  prod    R47 defaults (1 s quote cooldown): most updates stop before risk
  stress  cooldown 0: almost every update re-quotes, so risk runs on most events

Usage: python e2e.py --src <tree>/src --profile stress --events 200000 [--cpu 4]
Prints one JSON line: digest, event count, per-event service cycles percentiles,
per-stage cycles from the command stamps, compile/load seconds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def build_stream(n_events: int, n_sym: int, seed: int):
    cache = HERE.parents[2] / "perf_out" / f"stream_{n_events}_{n_sym}_{seed}.npz"
    if cache.exists():
        z = np.load(cache)
        return z["rows"], z["dt"], int(z["wall0"])
    rows, dt, wall0 = _build_stream(n_events, n_sym, seed)
    cache.parent.mkdir(exist_ok=True)
    np.savez(cache, rows=rows, dt=dt, wall0=wall0)
    return rows, dt, wall0


def _build_stream(n_events: int, n_sym: int, seed: int):
    from hft_platform.hotpath import layout as L

    rng = np.random.default_rng(seed)
    rows = np.zeros((n_events, L.EVENT_WIDTH), dtype=np.int64)
    dt = rng.integers(20_000, 3_000_000, n_events)
    mid = np.full(n_sym, 23000 * 10000 * 2, dtype=np.int64)
    sym = rng.integers(0, n_sym, n_events)
    tick = rng.random(n_events) < 0.25
    wall0 = 1_795_000_000 * 1_000_000_000 + 2 * 3_600_000_000_000
    exch = wall0
    for i in range(n_events):
        s = int(sym[i])
        exch += int(dt[i])
        r = rows[i]
        r[L.EV_SYM] = s
        r[L.EV_EXCH_TS] = exch
        r[L.EV_LOCAL_TS] = exch + 50_000
        mid[s] += int(rng.integers(-2, 3)) * 10000 * 2
        if tick[i]:
            r[L.EV_KIND] = L.KIND_TICK
            r[L.EV_LAST_PX] = mid[s] // 2 + int(rng.integers(-1, 2)) * 10000
            r[L.EV_LAST_QTY] = int(rng.integers(1, 20))
            if rng.random() < 0.3:
                r[L.EV_N_ASK] = 1
                r[L.EV_N_BID] = int(rng.choice((-1, 1)))
            continue
        r[L.EV_KIND] = L.KIND_BIDASK
        spread = int(rng.choice((1, 1, 2, 5, 6, 8, 12))) * 10000
        if rng.random() < 0.02:
            spread = -10000
        bb = mid[s] // 2 - spread // 2
        ba = bb + spread
        nb = int(rng.choice((5, 5, 5, 4, 3, 1, 0)))
        na = int(rng.choice((5, 5, 5, 4, 2, 1, 0)))
        r[L.EV_N_BID] = nb
        r[L.EV_N_ASK] = na
        for k in range(nb):
            r[L.EV_BID_PX + k] = bb - k * 10000
            r[L.EV_BID_QTY + k] = int(rng.integers(0 if k else 1, 60))
        for k in range(na):
            r[L.EV_ASK_PX + k] = ba + k * 10000
            r[L.EV_ASK_QTY + k] = int(rng.integers(0 if k else 1, 60))
        r[L.EV_SOURCE_SEQ] = i + 1
    return rows, dt, wall0


def make_engine(n_sym: int, profile: str, manual: bool = True):
    import hft_platform.hotpath.engine as E

    defaults = {
        "spread_threshold_pts": 5,
        "quote_cooldown_ms": 1000,
        "stale_quote_max_ticks": 3,
        "qi_skew_threshold": 0.10,
        "qi_widen_ticks": 1,
        "max_pos": 4,
        "pe_danger_threshold": 0.0,
        "pe_window": 100,
        "queue_cancel_threshold": 1.0,
        "mfg_skew_z_threshold": 2.0,
        "mfg_ema_alpha": 0.01,
        "toxicity_max": 9999,
    }
    E._python_defaults = lambda: dict(defaults)
    params = dict(defaults)
    if profile == "stress":
        params["quote_cooldown_ms"] = 0
        params["spread_threshold_pts"] = 1
    t0 = time.perf_counter()
    eng = E.HotPathEngine(
        [f"S{i}" for i in range(n_sym)],
        [10000] * n_sym,
        params,
        event_capacity=1 << 12,
        command_capacity=1 << 14,
        feedback_capacity=1 << 14,
        manual_clock=manual,
    )
    return eng, time.perf_counter() - t0


def publish_risk(eng, wall, mono):
    from hft_platform.hotpath import risk as R

    ctl, rk = eng.ctl, eng.rk
    ctl[R.K_TRADING_ENABLED] = 1
    ctl[R.K_MAX_LOTS] = 6
    ctl[R.K_PUBLISH_MONO] = mono
    ctl[R.K_PUBLISH_MAX_AGE] = 1 << 60
    ctl[R.K_SG_STATE] = R.SG_NORMAL
    boundary = R.p5_boundary(wall)
    R.p5_dl_write(ctl, R.DL_MODE_EXACT, 0, 0, 0, wall, mono, 0, 0, 5_000_000, 2_000_000, 1_000_000, 60 * 10**9, boundary, 0, 0)
    for s in range(rk.shape[0]):
        R.rk_write_row(rk, s, 40000 * 10000, 1 << 50, 1 << 49, 10, 0, 0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--profile", default="stress")
    ap.add_argument("--events", type=int, default=200_000)
    ap.add_argument("--symbols", type=int, default=4)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--batch", type=int, default=256)
    ap.add_argument("--cpu", type=int, default=None)
    ap.add_argument("--clock", default="manual", choices=("manual", "tsc"), help="tsc: the real TSC clock; the digest then depends on timing")
    ap.add_argument("--dump", default=None, help="write the digested command rows to this .npy")
    args = ap.parse_args()
    sys.path.insert(0, str(HERE))
    import winenv

    env = winenv.setup(args.cpu)
    sys.path.insert(0, args.src)
    from hft_platform.hotpath import kernel as K
    from hft_platform.hotpath import layout as L
    from hft_platform.hotpath import risk as R
    from hft_platform.hotpath.ring import ring_put_many

    manual = args.clock == "manual"
    eng, compile_s = make_engine(args.symbols, args.profile, manual)
    rows, dt, wall0 = build_stream(args.events, args.symbols, args.seed)
    mono0 = 10**12
    if not manual:
        # exchange and local stamps shifted to now, so nothing reads as stale against the real clock
        shift = time.time_ns() - wall0
        rows = rows.copy()
        for col in (L.EV_EXCH_TS, L.EV_LOCAL_TS):
            rows[:, col] += shift
        wall0 += shift
        mono0 = time.monotonic_ns()
    wall, mono = wall0, mono0
    if manual:
        eng.use_manual_clock(wall, mono)
    publish_risk(eng, wall, mono)
    for s_ in range(args.symbols):
        eng.push_feedback(L.FBK_SYMBOL_ENABLE, s_, 0, 0, 0, 0, 1, 0, 0)
        eng.push_feedback(L.FBK_R47_POSITION, s_, 0, 0, 0, 0, 0, 0, 0)
    rng = np.random.default_rng(args.seed + 1)
    ev = eng.events
    svc = np.zeros(args.events, dtype=np.int64)
    lat = np.zeros(1 << 20, dtype=np.int64)
    svc_ring = np.zeros(1 << 20, dtype=np.int64)
    out_rows = []
    stage = {"r47": [], "risk_emit": []}
    keep = [c for c in range(L.CMD_WIDTH) if c not in (L.CMD_INGEST_TSC, L.CMD_DONE_TSC, L.CMD_T0_TSC, L.CMD_TAKE_TSC, L.CMD_CB_TSC, L.CMD_R47_T0, L.CMD_R47_T1)]
    args_k = eng._args()
    done_total = 0
    working = [[0, 0] for _ in range(args.symbols)]
    t_run = time.perf_counter()
    for b0 in range(0, args.events, args.batch):
        chunk = rows[b0 : b0 + args.batch]
        # the manual clock is one value per drain: advance it to the batch's last event
        wall += int(dt[b0 : b0 + args.batch].sum())
        mono += int(dt[b0 : b0 + args.batch].sum())
        if manual:
            eng.set_clock(wall, mono)
            eng.ctl[R.K_PUBLISH_MONO] = mono
        else:
            # the publisher ran about 1 ms ago, not this instant: a kernel clock a few ns behind must not read as "before the publish"
            eng.reanchor_clock()
            eng.ctl[R.K_PUBLISH_MONO] = time.monotonic_ns() - 1_000_000
        n_put = ring_put_many(ev.slots, ev.cursors, ev.mask, chunk)
        assert n_put == len(chunk)
        n = K.drain_timed(*args_k, len(chunk), lat, svc_ring, len(lat) - 1, done_total)
        assert n == len(chunk)
        svc[done_total : done_total + n] = svc_ring[done_total : done_total + n]
        done_total += n
        cur = eng.cmds.cursors
        tail, head = int(cur[K.TAIL]), int(cur[K.HEAD])
        slots = eng.cmds.slots
        for i in range(tail, head):
            r = slots[i & eng.cmds.mask]
            out_rows.append(r[keep].copy())
            if r[L.CMD_R47_T1]:
                stage["r47"].append(int(r[L.CMD_R47_T1] - r[L.CMD_R47_T0]))
            if r[L.CMD_T0_TSC]:
                stage["risk_emit"].append(int(r[L.CMD_DONE_TSC] - r[L.CMD_T0_TSC]))
            kind = int(r[L.CMD_KIND])
            s, side, qty = int(r[L.CMD_SYM]), int(r[L.CMD_SIDE]), int(r[L.CMD_QTY])
            if kind == L.OP_NEW:
                u = rng.random()
                if u < 0.2:
                    eng.push_feedback(L.FBK_FILL, s, side, qty, 0, 0, 0, 0, done_total)
                    eng.push_feedback(L.FBK_TERMINAL, s, side, 0, 0, 0, 0, 0, done_total)
                elif u < 0.4:
                    eng.push_feedback(L.FBK_TERMINAL, s, side, 0, qty, 0, 0, 0, done_total)
                else:
                    working[s][side] += qty
                    eng.push_feedback(L.FBK_TRACKED, s, 0, 0, 0, 0, int(working[s][0] > 0), int(working[s][1] > 0), done_total)
            elif kind in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE) and working[s][side]:
                eng.push_feedback(L.FBK_TERMINAL, s, side, 0, working[s][side], 0, 0, 0, done_total)
                working[s][side] = 0
                eng.push_feedback(L.FBK_TRACKED, s, 0, 0, 0, 0, int(working[s][0] > 0), int(working[s][1] > 0), done_total)
        cur[K.TAIL] = head
    run_s = time.perf_counter() - t_run
    h = hashlib.sha256()
    cmd_arr = np.array(out_rows, dtype=np.int64).reshape(-1, len(keep))
    h.update(cmd_arr.tobytes())
    st = eng.state
    for a in (st["st"], st["fl"], st["pe_q"], st["pe_dq"], st["pe_cnt"], st["g"], eng.books, eng.imb, eng.ctl, eng.rk):
        h.update(np.ascontiguousarray(a).tobytes())
    if args.dump:
        np.save(args.dump, cmd_arr)
    ops = np.bincount(cmd_arr[:, 0], minlength=6).tolist() if len(cmd_arr) else []

    def pct(a):
        a = np.asarray(a, dtype=np.int64)
        if not len(a):
            return None
        q = np.percentile(a, [50, 99, 99.9])
        return {"n": int(len(a)), "p50": float(q[0]), "p99": float(q[1]), "p999": float(q[2]), "mean": float(a.mean())}

    warm = svc[args.events // 10 :]
    print(
        json.dumps(
            {
                "src": args.src,
                "profile": args.profile,
                "events": args.events,
                "digest": h.hexdigest(),
                "commands": len(cmd_arr),
                "g": {"stats": int(eng.state["g"][0]), "spread_blk": int(eng.state["g"][3]), "quotes": int(eng.state["g"][4]), "nonpos": int(eng.state["g"][5]), "stale_skip": int(eng.state["g"][12]), "cmd_full": int(eng.state["g"][13]), "events": int(eng.state["g"][14])},
                "reject_reasons": {int(r): int(c) for r, c in zip(*np.unique(cmd_arr[cmd_arr[:, 0] == L.OP_REJECT][:, keep.index(L.CMD_REASON)], return_counts=True))} if len(cmd_arr) else {},
                "ops": ops,
                "svc_tsc": pct(warm),
                "r47_tsc": pct(stage["r47"]),
                "risk_emit_tsc": pct(stage["risk_emit"]),
                "compile_or_load_s": round(compile_s, 2),
                "run_s": round(run_s, 2),
                "env": env,
                "mem": winenv.peak_mib(),
            }
        )
    )


if __name__ == "__main__":
    main()
