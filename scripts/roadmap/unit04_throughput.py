#!/usr/bin/env python3
"""Measure synthetic dedup plus position-update throughput against a Python oracle.

This model excludes callback parsing, routing, delivery, storage and services.
"""

import argparse
import time
from collections import deque

import numpy as np
from numba import njit
from unit04_count_sim import apply_identity

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.positions import Position
from hft_platform.hotpath.unit04_position import update_position


@njit(nogil=True)
def simulate(count):
    present = np.zeros(20_000, dtype=np.uint8)
    fifo = np.empty(10_000, dtype=np.int64)
    fifo_state = np.zeros(2, dtype=np.int64)
    position = np.zeros(5, dtype=np.int64)
    trace = np.empty((count, 5), dtype=np.int64)
    accepted = 0
    rejected = 0
    for index in range(count):
        block = index // 20_000
        offset = index % 20_000
        identity = (block % 2) * 10_000 + (offset if offset < 10_000 else 19_999 - offset)
        if apply_identity(identity, present, fifo, fifo_state):
            accepted += 1
            if not update_position(position, identity % 2, 1, 1_000_000 + (identity % 100) * 100, 1, identity, 10):
                rejected += 1
        for field in range(5):
            trace[index, field] = position[field]
    return accepted, rejected, position, trace


def oracle(count, trace):
    queue = deque()
    seen = set()
    position = Position("synthetic", "synthetic", "TEST")
    fills = [
        FillEvent(
            fill_id=str(identity),
            account_id="synthetic",
            order_id=str(identity),
            strategy_id="synthetic",
            symbol="TEST",
            side=Side(identity % 2),
            qty=1,
            price=1_000_000 + (identity % 100) * 100,
            fee=1,
            tax=0,
            ingest_ts_ns=identity,
            match_ts_ns=identity,
        )
        for identity in range(20_000)
    ]
    accepted = 0
    mismatches = 0
    for index in range(count):
        block, offset = divmod(index, 20_000)
        identity = (block % 2) * 10_000 + (offset if offset < 10_000 else 19_999 - offset)
        if identity not in seen:
            if len(queue) == 10_000:
                seen.remove(queue.popleft())
            queue.append(identity)
            seen.add(identity)
            position.update(fills[identity], contract_multiplier=10)
            accepted += 1
        expected = (
            position.net_qty,
            position.avg_price_scaled,
            position.realized_pnl_scaled,
            position.fees_scaled,
            position.last_update_ts,
        )
        mismatches += int(tuple(trace[index]) != expected)
    return mismatches, (
        accepted,
        0,
        (
            position.net_qty,
            position.avg_price_scaled,
            position.realized_pnl_scaled,
            position.fees_scaled,
            position.last_update_ts,
        ),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count must be positive")
    simulate(1)
    started = time.perf_counter()
    accepted, rejected, position, trace = simulate(args.count)
    elapsed = time.perf_counter() - started
    actual = (accepted, rejected, tuple(position))
    mismatches, expected = oracle(args.count, trace)
    print(f"callbacks={args.count} elapsed_s={elapsed:.6f} callbacks_per_s={args.count / elapsed:.0f}")
    print(f"actual={actual} python_oracle={expected} per_event_mismatches={mismatches}")
    if actual != expected or mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
