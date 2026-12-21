"""Sustained committed market-data events/s for HFT_MD_WORKERS N in {0,1,2,4,8} (P3).

N=0 mirrors today's chain: producer thread -> call_soon_threadsafe per event -> LOB + feature + commit on
the loop. N>=1 uses ShardedMDPipeline: producer thread offers, workers run LOB + feature + L1 snapshot,
the loop commits in budgeted batches. Normalization is excluded (events are pre-built BidAskEvents).

--hotpath-symbols K runs the compiled hot path on the first K symbols at the same time. For each of their quotes the
producer (the broker thread) packs the row (QuotePacker) and then offers the quote with its tap sequence.
--hotpath-drive thread (default) runs the numba kernel on its own busy-polling thread, as #762 measured it, and
reports ring->decision latency from the kernel's own TSC stamps (EV_INGEST_TSC to end of processing).
--hotpath-drive inline drains the kernel on the producer thread after each pack (HotPathEngine.drain), and reports
the producer's wall time for pack+drain. Both report the pack time and check that every committed tapped quote saw
its own tap sequence on the worker, in per-symbol tap order. Orders are never enabled; the kernel decides only.
The R47 parameters are the ones the compiled kernel accepts (LIVE_PARAMS in tests/unit/hotpath/test_hotpath_assembly.py).
Every tapped quote gets an exchange timestamp, as the broker stamps every quote. The worker's tap sequence travels in
the result's R_FEATURE_UPDATE slot so the commit can check the lockstep key.

Usage: PYTHONPATH=src python scripts/latency/md_sharded_bench.py [--events 60000] [--symbols 32] [--hotpath-symbols 1]
Prints one JSON object (includes python version and gil_enabled).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time

import numpy as np

from hft_platform.events import BidAskEvent, MetaData
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.feed_adapter.normalizer import clear_pending_tap_seq, pending_tap_seq, set_pending_tap_seq
from hft_platform.services._md_sharded import R_FEATURE_UPDATE, CommittedMDView, ShardedMDPipeline

TARGET_EV_S = 11_500

_R47_PARAMS_KERNEL_ACCEPTS = {
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "queue_ema_alpha": 0.05,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "spread_threshold_pts": 5,
    "toxicity_max": 9999,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "stale_quote_max_ticks": 3,
    "quote_cooldown_ms": 1000,
    "max_pos": 1,
}


class _Tap:
    """Inline-drive stand-in: pack the quote, drain the kernel, return the tap sequence (broker thread)."""

    def __init__(self, symbols: list[str], drive: str) -> None:
        from hft_platform.hotpath.engine import HotPathEngine
        from hft_platform.hotpath.ingest import QuotePacker

        self.drive = drive
        self.engine = HotPathEngine(symbols, [10_000] * len(symbols), _R47_PARAMS_KERNEL_ACCEPTS)
        self.packer = QuotePacker(self.engine.events, self.engine.symbol_ids, [10_000] * len(symbols))
        self.symbols = frozenset(symbols)
        self.samples: list[int] = []
        self.issued: dict[str, list[int]] = {s: [] for s in symbols}
        self.kernel_events = 0
        if drive == "thread":
            self.engine.start(record_latency=True)

    def __call__(self, ev: BidAskEvent, book: tuple) -> int:
        broker_stamped_ts = time.time_ns()
        t0 = time.perf_counter_ns()
        seq = self.packer.push_bidask(ev.symbol, broker_stamped_ts, *book)
        if seq and self.drive == "inline":
            self.engine.drain(256, 256)
        self.samples.append(time.perf_counter_ns() - t0)
        if seq:
            self.issued[ev.symbol].append(seq)
        return seq

    def close(self) -> None:
        """Stop the kernel; with the thread drive, first let it finish the rows already queued."""
        if self.drive == "thread":
            deadline = time.monotonic() + 5.0
            while self._processed() < sum(len(v) for v in self.issued.values()) and time.monotonic() < deadline:
                time.sleep(0.001)
        self.engine.stop()
        self.kernel_events = self.engine.total_events

    def _processed(self) -> int:
        from hft_platform.hotpath.ring import TAIL

        return int(self.engine.events.cursors[TAIL])

    def report(self, seen: dict[str, list[int]]) -> dict:
        def pct(a: np.ndarray, q: float) -> int:
            return int(np.percentile(a, q)) if a.size else 0

        wall = np.asarray(self.samples, dtype=np.int64)
        key = "tap_pack_ns" if self.drive == "thread" else "tap_pack_drain_ns"
        out = {
            "hotpath_drive": self.drive,
            "tapped_quotes": int(wall.size),
            f"{key}_p50": pct(wall, 50),
            f"{key}_p99": pct(wall, 99),
            f"{key}_p999": pct(wall, 99.9),
            "kernel_events": int(self.kernel_events),
            "tap_seq_lockstep_ok": all(seen.get(s, []) == self.issued[s] for s in self.symbols),
        }
        if self.drive == "thread":
            n = min(int(self.kernel_events), len(self.engine.lat))
            ns = self.engine.lat[:n].astype(np.float64) * self.engine.ns_per_tick
            svc = self.engine.svc[:n].astype(np.float64) * self.engine.ns_per_tick
            out.update(
                {
                    "ring_to_decision_ns_p50": pct(ns, 50),
                    "ring_to_decision_ns_p99": pct(ns, 99),
                    "ring_to_decision_ns_p999": pct(ns, 99.9),
                    "kernel_service_ns_p50": pct(svc, 50),
                    "kernel_service_ns_p99": pct(svc, 99),
                }
            )
        return out


def _books(events: list[BidAskEvent], symbols: frozenset[str]) -> list[tuple | None]:
    """Broker-style float books for tapped events, built before the clock starts."""
    out: list[tuple | None] = []
    for ev in events:
        if ev.symbol not in symbols:
            out.append(None)
            continue
        out.append(
            (
                [p / 10_000 for p in ev.bids[:, 0]],
                [int(q) for q in ev.bids[:, 1]],
                [p / 10_000 for p in ev.asks[:, 0]],
                [int(q) for q in ev.asks[:, 1]],
            )
        )
    return out


def _build_events(n_events: int, n_symbols: int) -> list[BidAskEvent]:
    symbols = [f"BENCH{i:03d}" for i in range(n_symbols)]
    events = []
    for i in range(n_events):
        sym = symbols[i % n_symbols]
        base = 200_000_000 + (i % 50) * 10_000  # x10000 scaled ints
        bids = np.array([[base - k * 10_000, 5 + k] for k in range(5)], dtype=np.int64)
        asks = np.array([[base + (k + 1) * 10_000, 5 + k] for k in range(5)], dtype=np.int64)
        meta = MetaData(seq=i, source_ts=i, local_ts=i, topic="bidask")
        events.append(BidAskEvent(meta=meta, symbol=sym, bids=bids, asks=asks, is_snapshot=True))
    return events


def _make_compute(lob: LOBEngine):
    fe = getattr(lob, "feature_engine", None)

    def compute(event: BidAskEvent, w: object = None) -> tuple:
        stats = lob.process_event(event)
        sym = event.symbol
        feats = fe.get_feature_tuple(sym) if fe else None
        tap_seq_seen_on_worker = pending_tap_seq()
        return (sym, event, stats, tap_seq_seen_on_worker, lob.get_l1_scaled(sym), feats, None, getattr(w, "epoch", 0))

    return compute


def _note_tap(seen: dict[str, list[int]], r: tuple) -> None:
    if r[R_FEATURE_UPDATE]:
        seen.setdefault(r[0], []).append(r[R_FEATURE_UPDATE])


async def _run_inline(events: list[BidAskEvent], tap: _Tap | None, books: list) -> tuple[float, dict]:
    loop = asyncio.get_running_loop()
    lob = LOBEngine()
    compute = _make_compute(lob)
    view = CommittedMDView()
    done = asyncio.Event()
    count = [0]
    total = len(events)
    seen: dict[str, list[int]] = {}

    def handle(ev: BidAskEvent, seq: int = 0) -> None:
        set_pending_tap_seq(seq)
        try:
            r = compute(ev)
        finally:
            clear_pending_tap_seq()
        view.publish(r[0], r)
        _note_tap(seen, r)
        count[0] += 1
        if count[0] == total:
            done.set()

    def produce() -> None:
        for ev, book in zip(events, books, strict=True):
            seq = tap(ev, book) if tap is not None and book is not None else 0
            loop.call_soon_threadsafe(handle, ev, seq)

    t0 = time.perf_counter()
    th = threading.Thread(target=produce)
    th.start()
    await done.wait()
    elapsed = time.perf_counter() - t0
    th.join()
    return total / elapsed, {"_seen": seen}


async def _run_sharded(events: list[BidAskEvent], n_workers: int, tap: _Tap | None, books: list) -> tuple[float, dict]:
    loop = asyncio.get_running_loop()
    lob = LOBEngine()
    view = CommittedMDView()
    total = len(events)
    done = asyncio.Event()
    seen: dict[str, list[int]] = {}

    def commit(r: tuple) -> None:
        view.publish(r[0], r)
        _note_tap(seen, r)

    pipe = ShardedMDPipeline(
        n_workers,
        total,
        256,
        _make_compute(lob),
        commit,
        symbol_of=lambda ev: ev.symbol,
    )
    pipe.start(loop)

    def produce() -> None:
        for ev, book in zip(events, books, strict=True):
            seq = tap(ev, book) if tap is not None and book is not None else 0
            pipe.offer(ev, seq)

    async def watch() -> None:
        while pipe.committed + pipe.drop_totals()[0] + sum(w.rejected for w in pipe._workers) < total:
            await asyncio.sleep(0.001)
        done.set()

    t0 = time.perf_counter()
    th = threading.Thread(target=produce)
    th.start()
    await watch()
    elapsed = time.perf_counter() - t0
    th.join()
    pipe.stop()
    stats: dict = {**pipe.stats(), "_seen": seen}
    return pipe.committed / elapsed, stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", type=int, default=60_000)
    ap.add_argument("--symbols", type=int, default=32)
    ap.add_argument("--workers", default="0,1,2,4,8")
    ap.add_argument("--hotpath-symbols", type=int, default=0, help="run the compiled hot path on the first K symbols")
    ap.add_argument("--hotpath-drive", choices=("thread", "inline"), default="thread")
    args = ap.parse_args()
    events = _build_events(args.events, args.symbols)
    hot = sorted({ev.symbol for ev in events})[: max(0, args.hotpath_symbols)]
    books = _books(events, frozenset(hot))
    results = []
    for n in (int(x) for x in args.workers.split(",")):
        tap = _Tap(hot, args.hotpath_drive) if hot else None
        try:
            if n == 0:
                ev_s, stats = asyncio.run(_run_inline(events, tap, books))
            else:
                ev_s, stats = asyncio.run(_run_sharded(events, n, tap, books))
        finally:
            if tap is not None:
                tap.close()
        if tap is not None:
            stats.update(tap.report(stats.pop("_seen", {})))
        results.append({"workers": n, "committed_ev_s": round(ev_s, 1), "meets_target": ev_s >= TARGET_EV_S, **stats})
    gil = sys._is_gil_enabled() if hasattr(sys, "_is_gil_enabled") else True
    print(
        json.dumps(
            {
                "python": sys.version.split()[0],
                "gil_enabled": gil,
                "events": args.events,
                "symbols": args.symbols,
                "hotpath_symbols": hot,
                "target_ev_s": TARGET_EV_S,
                "results": results,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
