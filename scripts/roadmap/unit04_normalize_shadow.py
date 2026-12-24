#!/usr/bin/env python3
"""Compare decoded integer kernel fields with full Python callback normalization."""

import argparse
import time

import numpy as np

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.hotpath.unit04_normalize import normalize_integer_fill


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    normalizer = ExecutionNormalizer()

    raw = [
        RawExecEvent(
            "deal",
            {
                "ordno": "synthetic-order",
                "code": "TEST",
                "action": action,
                "price": price,
                "quantity": qty,
                "account_id": "synthetic-account",
                "custom_field": "synthetic-strategy",
                "seqno": "synthetic-fill",
                "ts": ts,
            },
            1,
        )
        for action, price, qty, ts in (
            ("Buy", 100, 1, 1_700_000_000_000_000_001),
            ("Sell", 101, 2, 1_700_000_000_000_000_002),
        )
    ]
    output = np.zeros(4, dtype=np.int64)
    decoded = [
        np.array([event.data["price"], event.data["quantity"], side, event.data["ts"], 10_000], dtype=np.int64)
        for side, event in enumerate(raw)
    ]
    times = np.empty(args.samples, dtype=np.int64)
    python_times = np.empty(args.samples, dtype=np.int64)
    normalize_integer_fill(output, decoded[0])
    mismatches = 0
    for i in range(args.samples):
        index = i % 2
        started = time.perf_counter_ns()
        ok = normalize_integer_fill(output, decoded[index])
        times[i] = time.perf_counter_ns() - started
        started = time.perf_counter_ns()
        fill = normalizer.normalize_fill(raw[index])
        python_times[i] = time.perf_counter_ns() - started
        if fill is None or not ok or tuple(output) != (fill.price, fill.qty, int(fill.side), fill.match_ts_ns):
            mismatches += 1
    print(f"samples={args.samples} mismatches={mismatches} scope=decoded_integer_fields_only")
    for name, values in (("kernel_call", times), ("python_full_normalizer", python_times)):
        p50, p99, p9999 = np.percentile(values, [50, 99, 99.99]) / 1_000
        print(f"{name}_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
