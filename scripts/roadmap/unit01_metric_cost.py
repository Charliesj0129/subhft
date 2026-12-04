#!/usr/bin/env python3
"""Paired local cost of one feed counter on synthetic book normalization.

This is not an end-to-end production workload or a measurement of all metrics.
Each pair performs identical normalization, adding only one counter increment.
"""

import argparse
import math
import time

import numpy as np

from hft_platform.feed_adapter.normalizer import _scale_book_levels
from hft_platform.observability.metrics import MetricsRegistry


def percentile(values: np.ndarray, p: float) -> int:
    return int(values[max(0, math.ceil(p * len(values)) - 1)])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    prices = (100.0, 101.0, 102.0, 103.0, 104.0)
    volumes = (1, 2, 3, 4, 5)
    expected = np.array([[1_000_000, 1], [1_010_000, 2], [1_020_000, 3], [1_030_000, 4], [1_040_000, 5]])
    if not np.array_equal(_scale_book_levels(prices, volumes, 10_000), expected):
        raise AssertionError("normalization oracle mismatch")
    counter = MetricsRegistry.get().feed_events_total.labels(type="bidask")
    initial_count = counter._value.get()
    baseline = np.empty(args.samples, dtype=np.int64)
    recorded = np.empty(args.samples, dtype=np.int64)
    for i in range(args.samples):
        for enabled in (i & 1, 1 - (i & 1)):
            start = time.perf_counter_ns()
            _scale_book_levels(prices, volumes, 10_000)
            if enabled:
                counter.inc()
            elapsed = time.perf_counter_ns() - start
            if enabled:
                recorded[i] = elapsed
            else:
                baseline[i] = elapsed
    count = counter._value.get() - initial_count
    base_mean = float(baseline.mean())
    recorded_mean = float(recorded.mean())
    print(f"pairs={args.samples} counter_delta={count:.0f} expected_delta={args.samples}")
    for name, values in (("baseline", baseline), ("with_counter", recorded)):
        values.sort()
        print(
            f"{name}_ns_p50={percentile(values, 0.5)} p99={percentile(values, 0.99)} "
            f"p99_99={percentile(values, 0.9999)}"
        )
    print(f"baseline_mean_ns={base_mean:.2f} with_counter_mean_ns={recorded_mean:.2f}")
    print(f"mean_overhead_percent={(recorded_mean / base_mean - 1) * 100:.3f}")
    return int(count != args.samples)


if __name__ == "__main__":
    raise SystemExit(main())
