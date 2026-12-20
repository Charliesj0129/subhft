"""Measure dirty-file fsync latency with concurrent independent writers."""

import argparse
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np


def measure(count: int, directory: str) -> np.ndarray:
    values = np.empty(count, dtype=np.int64)
    with tempfile.TemporaryFile(dir=directory) as file:
        for i in range(count):
            os.pwrite(file.fileno(), bytes((i & 255,)), 0)
            start = time.perf_counter_ns()
            os.fsync(file.fileno())
            values[i] = time.perf_counter_ns() - start
    return values


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--directory", default="/tmp")
    args = parser.parse_args()
    if args.workers < 1 or args.samples < args.workers:
        parser.error("require positive workers and samples >= workers")
    counts = [args.samples // args.workers + (i < args.samples % args.workers) for i in range(args.workers)]
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        arrays = list(pool.map(measure, counts, [args.directory] * args.workers))
    seconds = time.monotonic() - start
    samples = np.concatenate(arrays)
    p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99]) / 1000
    print(
        f"samples={len(samples)} workers={args.workers} seconds={seconds:.2f} "
        f"fsync_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}"
    )


if __name__ == "__main__":
    main()
