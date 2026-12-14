#!/usr/bin/env python3
"""Measure the full Python fill normalizer with a fixed synthetic callback."""

import argparse
import time

import numpy as np

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    normalizer = ExecutionNormalizer()
    raw = RawExecEvent(
        topic="deal",
        data={
            "ordno": "synthetic-order",
            "code": "TEST",
            "action": "Buy",
            "price": 100,
            "quantity": 1,
            "account_id": "synthetic-account",
            "custom_field": "synthetic-strategy",
            "seqno": "synthetic-fill",
            "ts": 1_000_000_000,
        },
        ingest_ts_ns=1_000_000_000,
    )
    first = normalizer.normalize_fill(raw)
    if first is None or first.price != 1_000_000 or first.qty != 1:
        raise RuntimeError("synthetic normalization failed")
    times = np.empty(args.samples, dtype=np.int64)
    mismatches = 0
    for index in range(args.samples):
        started = time.perf_counter_ns()
        result = normalizer.normalize_fill(raw)
        times[index] = time.perf_counter_ns() - started
        mismatches += result != first
    p50, p99, p9999 = np.percentile(times, [50, 99, 99.99]) / 1_000
    print(f"samples={args.samples} mismatches={mismatches} timer=perf_counter_ns", flush=True)
    print(f"python_normalization_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}", flush=True)
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
