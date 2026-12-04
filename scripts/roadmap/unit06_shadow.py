"""Compare a scalar kernel with the production comparator and time both primitives.

This is a local synthetic harness, not a service or broker latency measurement.
Each latency sample includes the Python-to-Numba boundary and clock overhead.
"""

from __future__ import annotations

import argparse
import time

import numpy as np

from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.hotpath.reconciliation import assert_reduce_only, has_drift


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1_000_000:
        parser.error("at least 1000000 samples are required")

    samples = args.samples
    drift_times = np.empty(samples, dtype=np.int64)
    reduce_times = np.empty(samples, dtype=np.int64)
    state = np.zeros(1, dtype=np.int64)
    has_drift(0, 0)
    assert_reduce_only(state)
    mismatches = 0
    reduce_mismatches = 0
    clock = time.perf_counter_ns
    for i in range(samples):
        local = (i % 17) - 8
        broker = local if i % 2 == 0 else -local + 1
        start = clock()
        actual = has_drift(local, broker)
        drift_times[i] = clock() - start
        expected = bool(ReconciliationService._compute_discrepancies(None, {"TMF": local}, {"TMF": broker}))
        mismatches += actual != expected
        state[0] = 0
        start = clock()
        assert_reduce_only(state)
        reduce_times[i] = clock() - start
        reduce_mismatches += state[0] != 1

    print(f"samples={samples} comparator_mismatches={mismatches} reduce_mismatches={reduce_mismatches}")
    for name, times in (("drift", drift_times), ("reduce_only_store", reduce_times)):
        p50, p99, p9999 = np.percentile(times, [50, 99, 99.99])
        print(f"{name} ns p50={p50:.0f} p99={p99:.0f} p99.99={p9999:.0f}")
    if mismatches or reduce_mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
