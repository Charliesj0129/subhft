"""T3 compiled kernels alone: per-call latency and single-thread throughput on varied synthetic input.

Latency: every event is copied into one hot row first (untimed: moving it between cores is what t3_md_ring.py measures),
then the kernel runs between two fenced TSC reads. Inputs are loaded and results stored inside the window, so neither the
compiler nor the core can move work out of it. The empty window is reported as timer_overhead and never subtracted.
Throughput: a plain loop over the whole stream; rows, bytes per row and wall time are printed.

Every scope is checked: normalization against the integers the stream was built from (all rows), books against numpy
column arithmetic (all rows), features against FeatureEngine and LOBEngine in Python (the first --oracle events), fills
against the values used to build them (all rows), Greeks against scipy (--oracle rows).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from typing import Any

import numpy as np

os.environ.setdefault("HFT_ORDER_MODE", "disabled")

import t3_md_common as C
from numba import njit
from t3_md_common import fenced_tsc

from hft_platform.events import BidAskEvent, MetaData
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.hotpath import exec_normalize as X
from hft_platform.hotpath import features as F
from hft_platform.hotpath import greeks as G
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import md_normalize as N
from hft_platform.hotpath.lob import lob_apply_one, new_books
from hft_platform.options.greeks import compute_greeks

SYMBOLS = 200
SINGLE_KERNELS = (
    "depth_imbalance",
    "microprice",
    "ofi_l1",
    "ema8_three",
    "ofi_depth_norm",
    "ret_autocov",
    "tob_survival",
    "impact_surprise",
    "deep_momentum",
    "toxicity",
    "aggregate_five_emas",
)
ALPHA = 2.0 / 9.0
SPEC = FeatureEngine(kernel_backend="python")._feature_set
WARMUP = np.array([s.warmup_min_events for s in SPEC.features], dtype=np.int64)


def raw_rows(ev: np.ndarray) -> np.ndarray:
    """The decoded SDK fields of the stream: decimal prices as float64, quantities, stamps."""
    raw = np.zeros((ev.shape[0], N.RAW_WIDTH), dtype=np.int64)
    real = raw.view(np.float64)
    raw[:, N.RAW_KIND] = ev[:, L.EV_KIND]
    raw[:, N.RAW_SYM] = ev[:, L.EV_SYM]
    raw[:, N.RAW_N_BID] = ev[:, L.EV_N_BID]
    raw[:, N.RAW_N_ASK] = ev[:, L.EV_N_ASK]
    raw[:, N.RAW_TS] = ev[:, L.EV_EXCH_TS]
    raw[:, N.RAW_LOCAL] = ev[:, L.EV_LOCAL_TS]
    five = L.MAX_LEVELS
    for px, qty, epx, eqty in (
        (N.RAW_BID_PX, N.RAW_BID_QTY, L.EV_BID_PX, L.EV_BID_QTY),
        (N.RAW_ASK_PX, N.RAW_ASK_QTY, L.EV_ASK_PX, L.EV_ASK_QTY),
    ):
        real[:, px : px + five] = ev[:, epx : epx + five] / 10_000.0
        raw[:, qty : qty + five] = ev[:, eqty : eqty + five]
    return raw


@njit(nogil=True)
def lat_normalize(raw, scales, warm, ticks, want):
    row = np.zeros(raw.shape[1], dtype=np.int64)
    out = np.zeros(L.EVENT_WIDTH, dtype=np.int64)
    bad = 0
    for i in range(raw.shape[0]):
        row[:] = raw[i]
        a = fenced_tsc()
        status = N.normalize_row(row, scales, 5_000_000_000, 5_000_000_000, out)
        b = fenced_tsc()
        bad += status != N.NORM_OK
        for j in range(L.EV_LOCAL_TS + 1):
            bad += out[j] != want[i, j]
        if i >= warm:
            ticks[i - warm] = b - a
    return bad


@njit(nogil=True)
def lat_book(ev, books, imb, warm, ticks, seen):
    row = np.zeros(ev.shape[1], dtype=np.int64)
    for i in range(ev.shape[0]):
        row[:] = ev[i]
        a = fenced_tsc()
        lob_apply_one(books, imb, row)
        b = fenced_tsc()
        s = row[L.EV_SYM]
        seen[i, 0] = books[s, L.BOOK_MID_X2]
        seen[i, 1] = books[s, L.BOOK_SPREAD]
        seen[i, 2] = books[s, L.BOOK_BID_DEPTH]
        seen[i, 3] = books[s, L.BOOK_ASK_DEPTH]
        if i >= warm:
            ticks[i - warm] = b - a


@njit(nogil=True)
def lat_features(ev, states, books, imb, warmup, warm, ticks, kinds, keep):
    row = np.zeros(ev.shape[1], dtype=np.int64)
    for i in range(ev.shape[0]):
        row[:] = ev[i]
        s = row[L.EV_SYM]
        lob_apply_one(books, imb, row)
        a = fenced_tsc()
        status = F.feature_process(states, books, row, s, F.N_V3, ALPHA, True, warmup)
        b = fenced_tsc()
        kinds[status] += 1
        if i < keep.shape[0]:
            keep[i, 0] = status
            for j in range(F.N_V3):
                keep[i, 1 + j] = states[s, F.I_VALUES + j]
        if i >= warm:
            ticks[i - warm] = b - a


@njit(nogil=True)
def lat_single(ev, states, books, imb, warm, ticks):
    """Each feature kernel in its own window, on the state the previous events left; prints nothing about the whole."""
    row = np.zeros(ev.shape[1], dtype=np.int64)
    x = np.zeros(16, dtype=np.int64)
    o = np.zeros(16, dtype=np.int64)
    t = np.zeros(12, dtype=np.int64)
    n = 0
    sink = 0
    for i in range(ev.shape[0]):
        row[:] = ev[i]
        s = row[L.EV_SYM]
        lob_apply_one(books, imb, row)
        b = books[s]
        st = states[s]
        if n % 3 == 0:
            F.feature_tick(st, 1 + (i & 7), 1 if i & 1 else -1, 1000)
        if b[L.BOOK_MID_X2] == 0:
            continue
        x[0] = b[L.BOOK_BEST_BID]
        x[1] = b[L.BOOK_BEST_ASK]
        x[2] = b[L.BOOK_MID_X2]
        x[3] = b[L.BOOK_SPREAD]
        x[4] = b[L.BOOK_BID_DEPTH]
        x[5] = b[L.BOOK_ASK_DEPTH]
        x[6] = row[L.EV_BID_QTY]
        x[7] = row[L.EV_ASK_QTY]
        x[8] = row[L.EV_EXCH_TS]
        fl = st[F.F_BASE :].view(np.float64)
        t[0] = fenced_tsc()
        o[0] = F.imbalance_ppm(x[4], x[5])
        t[1] = fenced_tsc()
        o[1] = F.microprice_x2(x[0], x[1], x[6], x[7], x[2])
        t[2] = fenced_tsc()
        o[2] = F.ofi_l1(st, x[0], x[1], x[6], x[7])
        t[3] = fenced_tsc()
        F.ema8_update(fl, ALPHA, True, o[2], x[3], o[0])
        t[4] = fenced_tsc()
        o[3] = F.ofi_depth_norm(fl, x[6], x[7])
        t[5] = fenced_tsc()
        o[4] = F.ret_autocov(st, x[2])[1]
        t[6] = fenced_tsc()
        o[5] = F.tob_survival(st, x[8], x[0], x[1])
        t[7] = fenced_tsc()
        o[6] = F.impact_surprise(st, fl, o[2], x[2], x[4], x[5])
        t[8] = fenced_tsc()
        deep = (row[8 + 5], row[9 + 5], row[10 + 5], row[11 + 5], row[8 + 15], row[9 + 15], row[10 + 15], row[11 + 15])
        o[7] = F.deep_momentum(st, fl, x[0], x[1], row[L.EV_N_BID], row[L.EV_N_ASK], deep)
        t[9] = fenced_tsc()
        o[8] = F.toxicity(st, fl)
        t[10] = fenced_tsc()
        F.aggregate_emas(fl, o[2], o[0], x[3])
        t[11] = fenced_tsc()
        st[F.I_PREV_BID] = x[0]
        st[F.I_PREV_ASK] = x[1]
        st[F.I_PREV_BID_QTY] = x[6]
        st[F.I_PREV_ASK_QTY] = x[7]
        for k in range(9):
            sink ^= o[k]
        n += 1
        if n > warm and n - warm <= ticks.shape[1]:
            for k in range(11):
                ticks[k, n - warm - 1] = t[k + 1] - t[k]
    return n - warm, sink


@njit(nogil=True)
def lat_fills(rows, symbols, orders, warm, ticks, want):
    row = np.zeros(rows.shape[1], dtype=np.int64)
    out = np.zeros(X.OUT_WIDTH, dtype=np.int64)
    bad = 0
    for i in range(rows.shape[0]):
        row[:] = rows[i]
        a = fenced_tsc()
        status = X.normalize_fill_row(row, symbols, orders, out)
        b = fenced_tsc()
        bad += status != X.FILL_OK
        for j in range(want.shape[1]):
            bad += out[j] != want[i, j]
        if i >= warm:
            ticks[i - warm] = b - a
    return bad


@njit(nogil=True)
def lat_greeks(rows, warm, ticks, out):
    row = np.zeros(rows.shape[1])
    one = np.zeros(G.GREEKS_WIDTH)
    for i in range(rows.shape[0]):
        row[:] = rows[i]
        a = fenced_tsc()
        G.greeks_one(row, one)
        b = fenced_tsc()
        out[i, :] = one
        if i >= warm:
            ticks[i - warm] = b - a


@njit(nogil=True)
def run_normalize(raw, scales, out):
    done = 0
    for i in range(raw.shape[0]):
        done += N.normalize_row(raw[i], scales, 5_000_000_000, 5_000_000_000, out[i & 1023]) == N.NORM_OK
    return done


@njit(nogil=True)
def run_books(ev, books, imb):
    for i in range(ev.shape[0]):
        lob_apply_one(books, imb, ev[i])
    return ev.shape[0]


@njit(nogil=True)
def run_features(ev, states, books, imb, warmup):
    done = 0
    for i in range(ev.shape[0]):
        lob_apply_one(books, imb, ev[i])
        done += F.feature_process(states, books, ev[i], ev[i, L.EV_SYM], F.N_V3, ALPHA, True, warmup) == F.FEAT_OK
    return done


def fill_rows(n: int, rng: np.random.Generator) -> tuple[np.ndarray, ...]:
    """Decoded deal reports for 200 symbols and 1,024 open orders, whose fill ids extend the registered order id."""
    symbols, orders = X.new_table(1 << 10), X.new_table(1 << 12)
    sym_words = np.array([X.pack_id(f"S{i:04d}") for i in range(SYMBOLS)], dtype=np.int64)
    for i, (a, b) in enumerate(sym_words.tolist()):
        X.table_put(symbols, a, b, i, 10_000, 1)
    for i in range(1024):
        X.table_put(orders, *X.pack_id(f"v{i:04d}"), i, i % 4, 1)
    fill_words = np.array([X.pack_id(f"v{i:04d}{t}") for i in range(1024) for t in ("71S", "72T")], dtype=np.int64)
    seq_words = np.array([X.pack_id(f"{i:06d}") for i in range(50_000)], dtype=np.int64)
    sym, order = rng.integers(0, SYMBOLS, n), rng.integers(0, 2048, n)
    price = rng.integers(2_000, 100_000_000, n)
    stamp = C.TS_BASE + rng.integers(0, 10**15, n)
    rows = np.zeros((n, X.IN_WIDTH), dtype=np.int64)
    real = rows.view(np.float64)
    seconds = rng.random(n) < 0.5
    rows[:, X.IN_QTY] = rng.integers(1, 100, n)
    rows[:, X.IN_SIDE] = rng.integers(0, 2, n)
    real[:, X.IN_PRICE] = price / 10_000.0
    rows[:, X.IN_TS] = stamp
    real[seconds, X.IN_TS] = stamp[seconds] / 1e9
    rows[:, X.IN_TS_IS_INT] = ~seconds
    rows[:, X.IN_INGEST] = stamp + 1_000
    rows[:, X.IN_SYMBOL : X.IN_SYMBOL + 2] = sym_words[sym]
    rows[:, X.IN_ORDER : X.IN_ORDER + 2] = fill_words[order]
    rows[:, X.IN_SEQ : X.IN_SEQ + 2] = seq_words[np.arange(n) % 50_000]
    rows[:, X.IN_CUSTOM : X.IN_CUSTOM + 2] = X.pack_id("R47")
    rows[:, X.IN_ACCOUNT : X.IN_ACCOUNT + 2] = X.pack_id("synthetic")
    want = np.empty((n, 8), dtype=np.int64)
    want[:, X.OUT_SYMBOL] = sym
    want[:, X.OUT_SIDE] = rows[:, X.IN_SIDE]
    want[:, X.OUT_QTY] = rows[:, X.IN_QTY]
    want[:, X.OUT_PRICE] = price
    want[:, X.OUT_MATCH_TS] = np.where(seconds, ((stamp / 1e9) * 1_000_000_000).astype(np.int64), stamp)
    want[:, X.OUT_INGEST] = rows[:, X.IN_INGEST]
    want[:, X.OUT_STRATEGY] = (order // 2) % 4
    want[:, X.OUT_ORDER_KEY] = order // 2
    return rows, symbols, orders, want


def greek_rows(n: int, rng: np.random.Generator) -> np.ndarray:
    rows = np.empty((n, G.IN_WIDTH))
    rows[:, G.IN_FUTURE] = rng.uniform(18_000, 24_000, n)
    rows[:, G.IN_STRIKE] = np.round(rows[:, G.IN_FUTURE] * rng.uniform(0.85, 1.15, n) / 50) * 50
    rows[:, G.IN_YEARS] = rng.uniform(1 / 365, 0.5, n)
    rows[:, G.IN_VOL] = rng.uniform(0.08, 0.6, n)
    rows[:, G.IN_RATE] = 0.015
    rows[:, G.IN_CALL] = rng.integers(0, 2, n)
    return rows


def check_books(ev: np.ndarray, seen: np.ndarray) -> int:
    bid, ask = ev[:, L.EV_BID_PX], ev[:, L.EV_ASK_PX]
    valid = (bid > 0) & (ask > 0) & (ask >= bid)
    want = np.column_stack(
        (
            np.where(valid, bid + ask, 0),
            np.where(valid, ask - bid, 0),
            ev[:, L.EV_BID_QTY : L.EV_BID_QTY + 5].sum(axis=1),
            ev[:, L.EV_ASK_QTY : L.EV_ASK_QTY + 5].sum(axis=1),
        )
    )
    return int((want != seen).sum())


def check_features(ev: np.ndarray, keep: np.ndarray) -> int:
    lob, engine = LOBEngine(), FeatureEngine(kernel_backend="python")
    bad = 0
    for i in range(keep.shape[0]):
        r = ev[i].tolist()
        nb, na = r[L.EV_N_BID], r[L.EV_N_ASK]
        bids = np.array([r[L.EV_BID_PX : L.EV_BID_PX + nb], r[L.EV_BID_QTY : L.EV_BID_QTY + nb]], np.int64).T.copy()
        asks = np.array([r[L.EV_ASK_PX : L.EV_ASK_PX + na], r[L.EV_ASK_QTY : L.EV_ASK_QTY + na]], np.int64).T.copy()
        event = BidAskEvent(MetaData(i + 1, r[L.EV_EXCH_TS], r[L.EV_LOCAL_TS]), f"S{r[L.EV_SYM]}", bids, asks)
        update = engine.process_lob_update(event, lob.process_event(event))
        got = keep[i].tolist()
        bad += (update is None) != (got[0] == F.FEAT_NONE) or (update is not None and list(update.values) != got[1:])
    return bad


def check_greeks(options: np.ndarray, got: np.ndarray) -> int:
    bad = 0
    for i in range(min(len(options), 2_000)):
        w = compute_greeks(*options[i, :5].tolist(), "C" if options[i, G.IN_CALL] else "P")
        bad += not np.allclose(got[i], [w.delta, w.gamma, w.theta, w.vega, w.rho], 1e-10, 1e-10)
    return bad


def rate_of(name: str, rows: int, row_bytes: int, threads: int, fn: Any, args: list[tuple], cpus: list[int]) -> dict:
    counts = [0] * threads
    gate = threading.Barrier(threads + 1)

    def body(k: int) -> None:
        os.sched_setaffinity(0, {cpus[k]})
        gate.wait()
        counts[k] = int(fn(*args[k]) or 0)

    pool = [threading.Thread(target=body, args=(k,)) for k in range(threads)]
    for t in pool:
        t.start()
    gate.wait()
    start = time.perf_counter()
    for t in pool:
        t.join()
    wall = time.perf_counter() - start
    return {
        "scope": name,
        "threads": threads,
        "rows": rows * threads,
        "counted": sum(counts),
        "bytes_per_row": row_bytes,
        "wall_s": round(wall, 4),
        "rows_per_s": round(rows * threads / wall),
    }


def run(n: int, warm: int, oracle: int, cpu: int, threads: int, symbols: int) -> dict[str, Any]:
    rate = C.ns_per_tick()
    total = n + warm
    ev = C.book_stream(total, symbols)
    raw = raw_rows(ev)
    scales = np.full(symbols, 10_000, dtype=np.int64)
    lat: dict[str, Any] = {"timer_overhead": C.timer_overhead(cpu, rate)}
    errors: dict[str, int] = {}
    ticks = np.zeros(n, dtype=np.int64)

    lat_normalize(raw[:10], scales, 5, ticks[:5], ev)
    errors["normalize"] = int(C.on_cpu(cpu, lat_normalize, raw, scales, warm, ticks, ev))
    lat["normalize_bidask_row"] = C.stats_ns(ticks, rate)

    seen = np.zeros((total, 4), dtype=np.int64)
    lat_book(ev[:10], *new_books(symbols), 5, ticks[:5], seen[:10])
    C.on_cpu(cpu, lat_book, ev, *new_books(symbols), warm, ticks, seen)
    errors["book"] = check_books(ev, seen)
    lat["bbo_book_update"] = C.stats_ns(ticks, rate)

    kinds, keep = np.zeros(5, dtype=np.int64), np.zeros((oracle, 1 + F.N_V3), dtype=np.int64)
    lat_features(ev[:10], F.new_states(symbols), *new_books(symbols), WARMUP, 5, ticks[:5], kinds.copy(), keep[:0])
    C.on_cpu(cpu, lat_features, ev, F.new_states(symbols), *new_books(symbols), WARMUP, warm, ticks, kinds, keep)
    errors["features"] = check_features(ev, keep)
    lat["feature_update_27"] = {**C.stats_ns(ticks, rate), "status_counts": kinds.tolist()}

    single = np.zeros((len(SINGLE_KERNELS), n), dtype=np.int64)
    lat_single(ev[:10], F.new_states(symbols), *new_books(symbols), 5, single[:, :0])
    got, _ = C.on_cpu(cpu, lat_single, ev, F.new_states(symbols), *new_books(symbols), warm // 2, single)
    for k, name in enumerate(SINGLE_KERNELS):
        lat[f"single_{name}"] = C.stats_ns(single[k, : min(got, n)], rate)

    rng = np.random.default_rng(C.STREAM_SEED)
    rows, codes, orders, want = fill_rows(total, rng)
    lat_fills(rows[:10], codes, orders, 5, ticks[:5], want)
    errors["fills"] = int(C.on_cpu(cpu, lat_fills, rows, codes, orders, warm, ticks, want))
    lat["fill_report_row"] = C.stats_ns(ticks, rate)

    options = greek_rows(total, rng)
    got_greeks = np.zeros((total, G.GREEKS_WIDTH))
    lat_greeks(options[:10], 5, ticks[:5], got_greeks)
    C.on_cpu(cpu, lat_greeks, options, warm, ticks, got_greeks)
    errors["greeks"] = check_greeks(options[:oracle], got_greeks)
    lat["greeks_one"] = C.stats_ns(ticks, rate)

    cpus = [cpu] + [c for c in range(2, os.cpu_count() or 2, 2) if c != cpu]
    out = np.zeros((1024, L.EVENT_WIDTH), dtype=np.int64)
    run_normalize(raw[:10], scales, out)
    run_books(ev[:10], *new_books(symbols))
    run_features(ev[:10], F.new_states(symbols), *new_books(symbols), WARMUP)
    G.greeks_batch(options[:10], got_greeks[:10])
    throughput = [
        rate_of("normalize", total, 256, 1, run_normalize, [(raw, scales, out)], cpus),
        rate_of("lob_update", total, 256, 1, run_books, [(ev, *new_books(symbols))], cpus),
    ]
    for t in (1, threads):
        args = [(ev, F.new_states(symbols), *new_books(symbols), WARMUP) for _ in range(t)]
        r = rate_of("lob_update + 27 features", total, 256, t, run_features, args, cpus)
        r["feature_values_per_s"] = round(r["counted"] * F.N_V3 / r["wall_s"])
        throughput.append(r)
    got_greeks[:] = np.nan
    r = rate_of("greeks", total, 48, 1, G.greeks_batch, [(options, got_greeks)], cpus)
    r["counted"] = int(np.isfinite(got_greeks).all(axis=1).sum())
    errors["greeks"] += check_greeks(options[:oracle], got_greeks)
    throughput.append(r)
    return {"latency": lat, "throughput": throughput, "oracle_errors": errors, "noise": C.gap_probe(cpu, rate)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--warmup", type=int, default=200_000)
    parser.add_argument("--oracle", type=int, default=20_000, help="events also run through the Python reference")
    parser.add_argument("--cpu", type=int, default=4)
    parser.add_argument("--threads", type=int, default=8, help="thread count of the multi-thread feature run")
    parser.add_argument(
        "--symbols", type=int, default=SYMBOLS, help="symbols in the book stream; each holds 1 KB of state"
    )
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--json", default=None)
    args = parser.parse_args()
    if args.samples < 1 or args.warmup < 10 or args.runs < 1:
        parser.error("--samples and --runs must be positive and --warmup at least 10")
    environment = C.environment()
    reports = []
    failed = False
    for index in range(args.runs):
        report = run(args.samples, args.warmup, args.oracle, args.cpu, args.threads, args.symbols)
        reports.append(report)
        print(
            f"\nrun {index + 1}/{args.runs}  {C.environment()['uptime']}\n" + C.table(list(report["latency"].items()))
        )
        for r in report["throughput"]:
            print(r)
        print("oracle_errors", report["oracle_errors"], "noise lost_pct", report["noise"]["lost_pct"], flush=True)
        failed |= any(report["oracle_errors"].values())
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"environment": environment, "command": " ".join(sys.argv), "runs": reports}, f, indent=2)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
