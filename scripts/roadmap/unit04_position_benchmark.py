#!/usr/bin/env python3
"""Time the bounded position kernel and compare every update with Python Position."""

import argparse
import time

import numpy as np

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.positions import Position
from hft_platform.hotpath.unit04_position import update_position


def make_fill(side, qty, price, ts):
    return FillEvent(
        fill_id="synthetic",
        account_id="synthetic",
        order_id="synthetic",
        strategy_id="synthetic",
        symbol="TEST",
        side=Side(side),
        qty=qty,
        price=price,
        fee=1,
        tax=0,
        ingest_ts_ns=ts,
        match_ts_ns=ts,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    fills = (
        make_fill(0, 2, 1_000_000, 1),
        make_fill(0, 1, 1_100_000, 2),
        make_fill(1, 4, 1_050_000, 3),
        make_fill(0, 1, 1_000_000, 4),
    )
    state = np.zeros(5, dtype=np.int64)
    position = Position("synthetic", "synthetic", "TEST")
    update_position(state, 0, 1, 1_000_000, 1, 1, 10)
    state.fill(0)
    timings = np.empty(args.samples, dtype=np.int64)
    python_timings = np.empty(args.samples, dtype=np.int64)
    mismatches = 0
    for index in range(args.samples):
        fill = fills[index % 4]
        started = time.perf_counter_ns()
        accepted = update_position(state, int(fill.side), fill.qty, fill.price, fill.fee, fill.match_ts_ns, 10)
        timings[index] = time.perf_counter_ns() - started
        started = time.perf_counter_ns()
        position.update(fill, contract_multiplier=10)
        python_timings[index] = time.perf_counter_ns() - started
        expected = (
            position.net_qty,
            position.avg_price_scaled,
            position.realized_pnl_scaled,
            position.fees_scaled,
            position.last_update_ts,
        )
        mismatches += int(not accepted or tuple(state) != expected)
    p50, p99, p9999 = np.percentile(timings, [50, 99, 99.99]) / 1_000
    print(f"samples={args.samples} mismatches={mismatches} timer=perf_counter_ns includes_python_call=yes")
    print(f"position_kernel_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
    p50, p99, p9999 = np.percentile(python_timings, [50, 99, 99.99]) / 1_000
    print(f"python_position_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
