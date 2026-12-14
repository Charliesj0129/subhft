"""Latency of a local atomic signal, not complete StormGuard HALT latency."""

from __future__ import annotations

import argparse
import time

import numpy as np

from hft_platform.hotpath.unit08_halt import raise_and_observe_halt


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    control = np.zeros(1, dtype=np.int64)
    samples = np.empty(args.samples, dtype=np.int64)
    raise_and_observe_halt(control)
    for i in range(args.samples):
        control[0] = 0
        start = time.perf_counter_ns()
        halted = raise_and_observe_halt(control)
        samples[i] = time.perf_counter_ns() - start
        if not halted:
            raise AssertionError("HALT signal was not observed")
    p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99])
    print(f"samples={args.samples} p50_ns={p50:.0f} p99_ns={p99:.0f} p99_99_ns={p9999:.0f}")
    print("Python-to-numba call plus same-thread release-store/acquire-load; no service wiring or contention.")


if __name__ == "__main__":
    main()
