"""T3 ring buffer: publish and consume cost, one-way hand-off between two cores and SPSC throughput.

Two nogil threads pinned to two CPUs share one hotpath SpscRing. Row width 32 is the event and command row in use (256
bytes, four cache lines); width 8 is one cache line and is reported separately, never in place of it.

  publish   ring_put of one row, fenced, while the other core consumes (row prepared before the window)
  consume   ring_take that returned a row, fenced; it includes fetching the row's lines from the producer's core
  ipc       TSC read before ring_put on one core -> TSC read after ring_take returned the row on the other
  spsc      rows moved per second, whole rows copied in and out, every word checked by the consumer

Rows are published at least --gap-ns apart in the latency runs, so the ring stays short and ipc is not queueing.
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

from hft_platform.hotpath import ring as R
from hft_platform.hotpath._intrinsics import cpu_relax, rdtsc

SPIN_LIMIT = 20_000_000_000


@njit(nogil=True)
def paced_put(slots, cursors, mask, n, warm, gap, ticks):
    row = np.zeros(slots.shape[1], dtype=np.int64)
    due = rdtsc()
    for i in range(n):
        for j in range(row.shape[0]):
            row[j] = i + j
        while rdtsc() < due:
            cpu_relax()
        a = fenced_tsc()
        row[1] = a
        ok = R.ring_put(slots, cursors, mask, row)
        b = fenced_tsc()
        while not ok:
            row[1] = rdtsc()
            ok = R.ring_put(slots, cursors, mask, row)
        if i >= warm:
            ticks[i - warm] = b - a
        due = b + gap


@njit(nogil=True)
def timed_take(slots, cursors, mask, n, warm, ticks, one_way):
    out = np.zeros(slots.shape[1], dtype=np.int64)
    bad = 0
    i = 0
    start = rdtsc()
    while i < n:
        a = fenced_tsc()
        if not R.ring_take(slots, cursors, mask, out):
            if a - start > SPIN_LIMIT:
                return -1
            continue
        b = fenced_tsc()
        start = b
        bad += out[0] != i
        for j in range(2, out.shape[0]):
            bad += out[j] != i + j
        if i >= warm:
            ticks[i - warm] = b - a
            one_way[i - warm] = b - out[1]
        i += 1
    return bad


@njit(nogil=True)
def stream_put(slots, cursors, mask, n, batch):
    rows = np.zeros((batch, slots.shape[1]), dtype=np.int64)
    sent = 0
    while sent < n:
        m = min(batch, n - sent)
        for i in range(m):
            for j in range(rows.shape[1]):
                rows[i, j] = sent + i + j
        done = 0
        while done < m:
            got = R.ring_put_many(slots, cursors, mask, rows[done:m])
            if got == 0:
                cpu_relax()
            done += got
        sent += m


@njit(nogil=True)
def stream_take(slots, cursors, mask, n, batch):
    rows = np.zeros((batch, slots.shape[1]), dtype=np.int64)
    got = 0
    bad = 0
    while got < n:
        m = R.ring_take_many(slots, cursors, mask, rows)
        if m == 0:
            cpu_relax()
        for i in range(m):
            wrong = 0
            for j in range(rows.shape[1]):
                wrong |= rows[i, j] ^ (got + i + j)
            bad += wrong != 0
        got += m
    return bad


def pair(cpus: tuple[int, int], put: Any, put_args: tuple, take: Any, take_args: tuple) -> tuple[Any, float]:
    """Run put and take on their CPUs; returns the consumer's result and the wall time."""
    box: list[Any] = []

    def produce() -> None:
        os.sched_setaffinity(0, {cpus[0]})
        put(*put_args)

    producer = threading.Thread(target=produce)
    consumer = threading.Thread(target=lambda: box.append(C.on_cpu(cpus[1], take, *take_args)))
    start = time.perf_counter()
    consumer.start()
    producer.start()
    producer.join()
    consumer.join()
    return box[0], time.perf_counter() - start


def run(args: argparse.Namespace, cpus: tuple[int, int], rate: float) -> dict[str, Any]:
    n = args.samples + args.warmup
    lat: dict[str, Any] = {"timer_overhead": C.timer_overhead(cpus[0], rate)}
    spsc = []
    for width in (32, 8):
        ring = R.SpscRing(args.capacity, width)
        view = (ring.slots, ring.cursors, ring.mask)
        put, take, way = (np.zeros(args.samples, dtype=np.int64) for _ in range(3))
        gap = int(args.gap_ns / rate)
        bad, _ = pair(
            cpus, paced_put, (*view, n, args.warmup, gap, put), timed_take, (*view, n, args.warmup, take, way)
        )
        if bad:
            raise RuntimeError(f"consumer saw {bad} wrong words at width {width}")
        lat[f"publish_{width * 8}B"] = C.stats_ns(put, rate)
        lat[f"consume_{width * 8}B"] = C.stats_ns(take, rate)
        lat[f"ipc_one_way_{width * 8}B"] = C.stats_ns(way, rate)
        for batch in (1, 64):
            ring = R.SpscRing(args.capacity, width)
            view = (ring.slots, ring.cursors, ring.mask)
            bad, wall = pair(cpus, stream_put, (*view, args.rows, batch), stream_take, (*view, args.rows, batch))
            if bad:
                raise RuntimeError(f"stream lost or changed {bad} rows")
            spsc.append(
                {
                    "bytes_per_row": width * 8,
                    "batch": batch,
                    "threads": "1 producer, 1 consumer",
                    "rows": args.rows,
                    "wall_s": round(wall, 4),
                    "rows_per_s": round(args.rows / wall),
                    "GB_per_s": round(args.rows * width * 8 / wall / 1e9, 2),
                }
            )
    noise = [C.gap_probe(c, rate, 2.0) for c in cpus]
    return {"latency": lat, "spsc": spsc, "noise": noise, "uptime": C.environment()["uptime"]}


def warm_kernels() -> None:
    ring = R.SpscRing(16, 8)
    view = (ring.slots, ring.cursors, ring.mask)
    few = np.zeros(4, dtype=np.int64)
    paced_put(*view, 4, 0, 0, few)
    timed_take(*view, 4, 0, few, few.copy())
    stream_put(*view, 4, 2)
    stream_take(*view, 4, 2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--warmup", type=int, default=100_000)
    parser.add_argument("--rows", type=int, default=50_000_000, help="rows per SPSC throughput run")
    parser.add_argument("--gap-ns", type=float, default=1_000.0)
    parser.add_argument("--capacity", type=int, default=1 << 10)
    parser.add_argument("--cpus", default="4,6", help="producer,consumer")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--json", default=None)
    args = parser.parse_args()
    if min(args.samples, args.rows, args.runs) < 1 or args.warmup < 0:
        parser.error("--samples, --rows and --runs must be positive and --warmup non-negative")
    first, second = (int(c) for c in args.cpus.split(","))
    warm_kernels()
    rate = C.ns_per_tick()
    reports = []
    for index in range(args.runs):
        report = run(args, (first, second), rate)
        reports.append(report)
        print(f"\nrun {index + 1}/{args.runs}  {report['uptime']}\n" + C.table(list(report["latency"].items())))
        for row in report["spsc"]:
            print(row)
        for g in report["noise"]:
            print(f"empty loop on cpu {g['cpu']}: lost_pct {g['lost_pct']}", flush=True)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"environment": C.environment(), "command": " ".join(sys.argv), "runs": reports}, f, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
