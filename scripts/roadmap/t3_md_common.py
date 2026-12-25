"""Shared pieces of the T3 market-data latency harnesses: fenced TSC, statistics, host noise, synthetic input.

Timer: fenced_tsc is LFENCE; RDTSC; LFENCE. The first fence waits until every earlier instruction, the timed kernel
included, has completed; the second keeps later work from starting before the stamp. Each sample is one
stamp-kernel-stamp window, so it contains the timer overhead, which is measured with the same loop around an empty
body and reported next to the results. It is never subtracted and no sample is dropped.

Host noise: gap_probe spins on the TSC and records the distance between consecutive reads on one pinned CPU. Such a
loop has no memory traffic and no code under test, so any gap far above its usual value is time the hypervisor, the
kernel or an interrupt took away from that CPU. It bounds from below the tail that any code on that CPU can show.
"""

from __future__ import annotations

import os
import platform
import subprocess
import threading
import time
from typing import Any, Callable

import numba
import numpy as np
from llvmlite import ir
from numba import njit, types
from numba.core import cgutils
from numba.extending import intrinsic

from hft_platform.hotpath import layout as L
from hft_platform.hotpath._intrinsics import rdtsc

PERCENTILES = (50.0, 99.0, 99.9, 99.99)
PX = 10_000
TS_BASE = 1_800_000_000_000_000_000
STREAM_SEED = 20261225


@intrinsic
def fenced_tsc(typingctx):
    sig = types.int64()

    def codegen(context, builder, signature, args):
        void = ir.FunctionType(ir.VoidType(), [])
        lfence = cgutils.get_or_insert_function(builder.module, void, "llvm.x86.sse2.lfence")
        counter = ir.FunctionType(ir.IntType(64), [])
        read = cgutils.get_or_insert_function(builder.module, counter, "llvm.readcyclecounter")
        builder.call(lfence, [])
        value = builder.call(read, [])
        builder.call(lfence, [])
        return value

    return sig, codegen


@njit
def _tsc_now():
    return rdtsc()


def ns_per_tick(sample_s: float = 0.25) -> float:
    """TSC period against CLOCK_MONOTONIC_RAW over sample_s; the narrowest of several paired reads anchors each end."""

    def paired() -> tuple[int, int]:
        best = None
        for _ in range(50):
            a = _tsc_now()
            mono = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
            b = _tsc_now()
            if best is None or b - a < best[0]:
                best = (b - a, (a + b) // 2, mono)
        assert best is not None
        return best[1], best[2]

    _tsc_now()
    t0, m0 = paired()
    time.sleep(sample_s)
    t1, m1 = paired()
    return (m1 - m0) / (t1 - t0)


def stats_ns(ticks: np.ndarray, rate: float) -> dict[str, float]:
    values = np.asarray(ticks, dtype=np.float64) * rate
    p = np.percentile(values, PERCENTILES, method="higher")
    out = {"n": int(values.size)}
    out.update({f"p{q:g}": round(float(v), 1) for q, v in zip(PERCENTILES, p, strict=True)})
    out["max"] = round(float(values.max()), 1)
    out["mean"] = round(float(values.mean()), 2)
    return out


@njit(nogil=True)
def _timer_loop(out):
    for i in range(out.shape[0]):
        a = fenced_tsc()
        b = fenced_tsc()
        out[i] = b - a


@njit(nogil=True)
def _gap_loop(duration, edges, counts, lost):
    start = rdtsc()
    prev = start
    n = 0
    while prev - start < duration:
        now = rdtsc()
        d = now - prev
        if d >= edges[0]:
            k = 0
            while k + 1 < edges.shape[0] and d >= edges[k + 1]:
                k += 1
            counts[k] += 1
            lost[k] += d
        prev = now
        n += 1
    return n


def on_cpu(cpu: int | None, fn: Callable[..., Any], *args: Any) -> Any:
    """Run fn on its own thread pinned to cpu and return its result; exceptions propagate."""
    box: list[Any] = []
    errors: list[BaseException] = []

    def body() -> None:
        try:
            if cpu is not None:
                os.sched_setaffinity(0, {cpu})
            box.append(fn(*args))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=body)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return box[0]


def timer_overhead(cpu: int | None, rate: float, n: int = 1_000_000) -> dict[str, float]:
    out = np.zeros(n, dtype=np.int64)
    _timer_loop(out[:1000])
    on_cpu(cpu, _timer_loop, out)
    return stats_ns(out, rate)


GAP_EDGES_NS = (200, 1_000, 5_000, 20_000, 100_000, 1_000_000)


def gap_probe(cpu: int, rate: float, seconds: float = 5.0) -> dict[str, Any]:
    """Interruptions of an empty TSC loop pinned to cpu: count and lost time per gap-size class."""
    edges = np.array([int(e / rate) for e in GAP_EDGES_NS], dtype=np.int64)
    counts = np.zeros(edges.shape[0], dtype=np.int64)
    lost = np.zeros(edges.shape[0], dtype=np.int64)
    _gap_loop(1000, edges, counts.copy(), lost.copy())
    n = on_cpu(cpu, _gap_loop, int(seconds * 1e9 / rate), edges, counts, lost)
    lost_ns = lost * rate
    return {
        "cpu": cpu,
        "seconds": seconds,
        "reads": int(n),
        "gaps_per_s": {f">={e}ns": round(float(counts[i:].sum()) / seconds, 1) for i, e in enumerate(GAP_EDGES_NS)},
        "lost_pct": {
            f">={e}ns": round(100.0 * float(lost_ns[i:].sum()) / (seconds * 1e9), 4) for i, e in enumerate(GAP_EDGES_NS)
        },
    }


def environment() -> dict[str, Any]:
    model = ""
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            model = next((x.split(":", 1)[1].strip() for x in f if x.startswith("model name")), "")
    except OSError:
        pass
    return {
        "cpu": model,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "numba": numba.__version__,
        "numpy": np.__version__,
        "uptime": subprocess.run(["uptime"], capture_output=True, text=True, check=False).stdout.strip(),
        "timer": "lfence;rdtsc;lfence, overhead included in every sample",
        "isolation": "none: WSL2 guest, no isolcpus, no frequency control, shared host",
    }


def book_stream(n: int, n_symbols: int = 200, seed: int = STREAM_SEED) -> np.ndarray:
    """n distinct packed BidAsk rows: per-symbol random-walk mids, 0 to 5 levels, one-sided, empty and crossed books.

    About 94 percent are two-sided with 5 levels, 3 percent thin (1 to 4 levels), 2 percent one-sided or empty and 1
    percent crossed. Symbols are drawn at random, so state rows are visited in no fixed order.
    """
    rng = np.random.default_rng(seed)
    ev = np.zeros((n, L.EVENT_WIDTH), dtype=np.int64)
    sym = rng.integers(0, n_symbols, n)
    order = np.argsort(sym, kind="stable")
    steps = rng.integers(-1, 2, n)
    walk = np.empty(n, dtype=np.int64)
    walk[order] = np.cumsum(steps[order])
    start = rng.integers(500, 25_000, n_symbols)
    mid = np.maximum(start[sym] + walk % 200, 20)
    ev[:, L.EV_KIND] = L.KIND_BIDASK
    ev[:, L.EV_SYM] = sym
    ev[:, L.EV_EXCH_TS] = TS_BASE + np.cumsum(rng.integers(1_000, 400_000, n))
    ev[:, L.EV_LOCAL_TS] = ev[:, L.EV_EXCH_TS] + rng.integers(100_000, 5_000_000, n)
    half = rng.integers(1, 4, n)
    kind = rng.random(n)
    n_bid = np.full(n, L.MAX_LEVELS)
    n_ask = np.full(n, L.MAX_LEVELS)
    thin = (kind >= 0.94) & (kind < 0.97)
    n_bid[thin] = rng.integers(1, 5, int(thin.sum()))
    n_ask[thin] = rng.integers(1, 5, int(thin.sum()))
    n_bid[(kind >= 0.97) & (kind < 0.98)] = 0
    n_ask[(kind >= 0.975) & (kind < 0.99)] = 0
    cross = kind >= 0.99
    ev[:, L.EV_N_BID] = n_bid
    ev[:, L.EV_N_ASK] = n_ask
    for k in range(L.MAX_LEVELS):
        ev[:, L.EV_BID_PX + k] = np.where(k < n_bid, (mid - half - k + 8 * cross) * PX, 0)
        ev[:, L.EV_ASK_PX + k] = np.where(k < n_ask, (mid + half + k) * PX, 0)
        ev[:, L.EV_BID_QTY + k] = np.where(k < n_bid, rng.integers(1, 200, n), 0)
        ev[:, L.EV_ASK_QTY + k] = np.where(k < n_ask, rng.integers(1, 200, n), 0)
    return ev


def table(rows: list[tuple[str, dict[str, float]]]) -> str:
    lines = ["| scope | n | P50 ns | P99 ns | P99.9 ns | P99.99 ns | max ns |", "|---|---:|---:|---:|---:|---:|---:|"]
    for name, s in rows:
        lines.append(f"| {name} | {s['n']} | {s['p50']} | {s['p99']} | {s['p99.9']} | {s['p99.99']} | {s['max']} |")
    return "\n".join(lines)
