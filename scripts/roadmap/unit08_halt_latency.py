"""Local StormGuard transition latency; no broker, callback or competing threads."""

from __future__ import annotations

import argparse
import contextlib
import os
import time

import numpy as np

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk.storm_guard import StormGuard


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    samples = np.empty(args.samples, dtype=np.int64)
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        guard = StormGuard()
        for i in range(args.samples):
            guard.state = StormGuardState.NORMAL
            started = time.perf_counter_ns()
            guard.trigger_halt("unit08 benchmark")
            samples[i] = time.perf_counter_ns() - started
            if guard.state != StormGuardState.HALT:
                raise AssertionError("HALT was not applied")
    p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99])
    print(f"samples={args.samples} p50_ns={p50:.0f} p99_ns={p99:.0f} p99_99_ns={p9999:.0f}")
    print("Includes synchronous transition, metrics and audit; no callback, contention, broker or live service.")


if __name__ == "__main__":
    main()
