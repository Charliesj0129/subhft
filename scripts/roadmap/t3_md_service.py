"""T3 market-data latency as reached from the real Python service entries (synthetic payloads, nothing is contacted).

One stream of SDK-shaped quote objects (Decimal prices, naive datetime stamps, 200 symbols, 0 to 5 levels) is pushed
through the calls the market-data service makes, in its order, and every call is timed on its own:

  normalize_bidask     MarketDataNormalizer.normalize_bidask(payload)       -> BidAskEvent
  lob_process_event    LOBEngine.process_event(event)                       -> LOBStatsEvent
  feature_update       FeatureEngine.process_lob_update(event, stats, ...)  -> FeatureUpdateEvent
  packer_bidask        QuotePacker.push_payload(payload)                    -> one committed event-ring row
  normalize_fill       ExecutionNormalizer.normalize_fill(raw)              -> FillEvent
  compute_greeks       options.greeks.compute_greeks(...)                   -> GreeksResult

Samples are perf_counter_ns differences around one call; the cost of an empty pair is reported as timer_overhead and is
not subtracted. The garbage collector stays on, as in the service. No sample is dropped.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import numpy as np

os.environ.setdefault("HFT_ORDER_MODE", "disabled")

import t3_md_common as C

from hft_platform.core import timebase
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.ring import SpscRing, ring_release
from hft_platform.options.greeks import compute_greeks

POOL = 50_000
SYMBOLS = 200


def symbol_name(i: int) -> str:
    return f"S{i:04d}"


def symbols_file() -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
        f.write("symbols:\n")
        for i in range(SYMBOLS):
            f.write(f"  - {{code: {symbol_name(i)}, exchange: TSE, price_scale: 10000}}\n")
        return f.name


def quote_pool(n: int) -> list[Any]:
    out = []
    for row in C.book_stream(n, SYMBOLS).tolist():
        nb, na = row[L.EV_N_BID], row[L.EV_N_ASK]
        out.append(
            SimpleNamespace(
                code=symbol_name(row[L.EV_SYM]),
                datetime=None,
                bid_price=[Decimal(p) / 10_000 for p in row[L.EV_BID_PX : L.EV_BID_PX + nb]],
                bid_volume=row[L.EV_BID_QTY : L.EV_BID_QTY + nb],
                ask_price=[Decimal(p) / 10_000 for p in row[L.EV_ASK_PX : L.EV_ASK_PX + na]],
                ask_volume=row[L.EV_ASK_QTY : L.EV_ASK_QTY + na],
            )
        )
    return out


def fill_pool(n: int) -> list[RawExecEvent]:
    rng = np.random.default_rng(C.STREAM_SEED)
    ts = time.time_ns()
    out = []
    for i in range(n):
        data = {
            "ordno": f"vA{i:05d}",
            "seqno": f"{i:06d}",
            "id": f"id{i:06d}",
            "code": symbol_name(int(rng.integers(0, SYMBOLS))),
            "action": "Buy" if rng.random() < 0.5 else "Sell",
            "price": float(rng.integers(2_000, 100_000)) / 4.0,
            "quantity": int(rng.integers(1, 50)),
            "account_id": "synthetic-account",
            "custom_field": "R47",
            "ts": (ts + i * 1_000_000) / 1e9,
        }
        out.append(RawExecEvent("deal", data, ts))
    return out


def option_pool(n: int) -> list[tuple[float, float, float, float, float, str]]:
    rng = np.random.default_rng(C.STREAM_SEED)
    f = rng.uniform(18_000, 24_000, n)
    k = np.round(f * rng.uniform(0.85, 1.15, n) / 50) * 50
    t = rng.uniform(1 / 365, 0.5, n)
    v = rng.uniform(0.08, 0.6, n)
    cp = np.where(rng.random(n) < 0.5, "C", "P")
    return [(float(a), float(b), float(c), float(d), 0.015, str(e)) for a, b, c, d, e in zip(f, k, t, v, cp)]


def overhead(n: int) -> dict[str, float]:
    clock = time.perf_counter_ns
    out = np.empty(n, dtype=np.int64)
    for i in range(n):
        a = clock()
        b = clock()
        out[i] = b - a
    return C.stats_ns(out, 1.0)


def market_data(n: int, warmup: int, feature_backend: str | None) -> dict[str, dict[str, float]]:
    """The three service calls in sequence on one stream, plus the packer on the same payloads."""
    path = symbols_file()
    try:
        norm = MarketDataNormalizer(path)
    finally:
        os.unlink(path)
    lob = LOBEngine()
    engine = FeatureEngine(kernel_backend=feature_backend)
    ring = SpscRing(1 << 12, L.EVENT_WIDTH)
    names = [symbol_name(i) for i in range(SYMBOLS)]
    packer = QuotePacker(ring, {s: i for i, s in enumerate(names)}, [10_000] * SYMBOLS)
    payloads = quote_pool(POOL)
    clock = time.perf_counter_ns
    t_norm, t_lob, t_feat, t_pack = (np.empty(n, dtype=np.int64) for _ in range(4))
    emitted = 0
    for i in range(-warmup, n):
        payload = payloads[i % POOL]
        payload.datetime = dt.datetime.now(timebase.TZINFO).replace(tzinfo=None)
        a = clock()
        event = norm.normalize_bidask(payload)
        b = clock()
        c = clock()
        stats = lob.process_event(event)
        d = clock()
        e = clock()
        update = engine.process_lob_update(event, stats, local_ts_ns=event.meta.local_ts)
        f = clock()
        g = clock()
        seq = packer.push_payload(payload)
        h = clock()
        if seq <= 0 or stats is None:
            raise RuntimeError(f"sample {i} was refused")
        ring_release(ring.cursors, ring.head())
        if i >= 0:
            t_norm[i], t_lob[i], t_feat[i], t_pack[i] = b - a, d - c, f - e, h - g
            emitted += update is not None
    return {
        "normalize_bidask": C.stats_ns(t_norm, 1.0),
        "lob_process_event": C.stats_ns(t_lob, 1.0),
        "feature_update": {**C.stats_ns(t_feat, 1.0), "emitted": emitted, "backend": engine.kernel_backend()},
        "packer_bidask": C.stats_ns(t_pack, 1.0),
    }


def fills(n: int, warmup: int) -> dict[str, dict[str, float]]:
    pool = fill_pool(POOL)
    norm = ExecutionNormalizer()
    clock = time.perf_counter_ns
    out = np.empty(n, dtype=np.int64)
    for i in range(-warmup, n):
        raw = pool[i % POOL]
        a = clock()
        fill = norm.normalize_fill(raw)
        b = clock()
        if fill is None:
            raise RuntimeError(f"fill {i} was refused")
        if i >= 0:
            out[i] = b - a
    return {"normalize_fill": C.stats_ns(out, 1.0)}


def greeks(n: int, warmup: int) -> dict[str, dict[str, float]]:
    pool = option_pool(POOL)
    clock = time.perf_counter_ns
    out = np.empty(n, dtype=np.int64)
    for i in range(-warmup, n):
        args = pool[i % POOL]
        a = clock()
        compute_greeks(*args)
        b = clock()
        if i >= 0:
            out[i] = b - a
    return {"compute_greeks": C.stats_ns(out, 1.0)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--warmup", type=int, default=50_000)
    parser.add_argument("--cpu", type=int, default=4)
    parser.add_argument("--parts", default="md,fills", help="comma list of md, fills, greeks")
    parser.add_argument("--feature-backend", default=None, help="FeatureEngine kernel_backend (default: its own)")
    parser.add_argument("--json", default=None)
    args = parser.parse_args()
    if args.samples < 1 or args.warmup < 0:
        parser.error("--samples must be positive and --warmup non-negative")
    os.sched_setaffinity(0, {args.cpu})
    parts = args.parts.split(",")
    results: dict[str, Any] = {"timer_overhead": overhead(1_000_000)}
    if "md" in parts:
        results.update(market_data(args.samples, args.warmup, args.feature_backend))
    if "fills" in parts:
        results.update(fills(args.samples, args.warmup))
    if "greeks" in parts:
        results.update(greeks(args.samples, min(args.warmup, 1000)))
    print(C.table(list(results.items())))
    environment = C.environment()
    print(environment["uptime"])
    report = {"environment": environment, "command": " ".join(sys.argv), "results": results}
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
