#!/usr/bin/env python3
"""Compare synthetic FIFO dedup decisions with ExecutionRouter on identical fills.

This is a component shadow, not a complete callback, position, or live path.
The timer includes Python-to-Numba call overhead. Disk persistence is disabled.
"""

import argparse
import asyncio
import os
import tempfile
import time
from unittest.mock import MagicMock

import numpy as np
from unit04_count_sim import apply_identity

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=100_000)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("count must be positive")
    with tempfile.TemporaryDirectory(prefix="unit04-shadow-") as directory:
        os.environ["HFT_FILL_DEDUP_PERSIST_PATH"] = os.path.join(directory, "dedup")
        os.environ["HFT_FILL_DEDUP_MAX_SIZE"] = "10000"
        router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
        router._maybe_persist_fill_dedup = lambda **_kwargs: None
        fills = [
            FillEvent(
                fill_id=str(i),
                account_id="synthetic",
                order_id=str(i),
                strategy_id="synthetic",
                symbol="TEST",
                side=Side.BUY,
                qty=1,
                price=1_000_000,
                fee=0,
                tax=0,
                ingest_ts_ns=1,
                match_ts_ns=1,
            )
            for i in range(20_000)
        ]
        present = np.zeros(20_000, dtype=np.uint8)
        fifo = np.empty(10_000, dtype=np.int64)
        state = np.zeros(2, dtype=np.int64)
        apply_identity(0, present, fifo, state)
        present.fill(0)
        state.fill(0)
        kernel_times = np.empty(args.count, dtype=np.int64)
        python_times = np.empty(args.count, dtype=np.int64)
        mismatches = 0
        for index in range(args.count):
            block, offset = divmod(index, 20_000)
            identity = (block % 2) * 10_000 + (offset if offset < 10_000 else 19_999 - offset)
            fill = fills[identity]
            started = time.perf_counter_ns()
            kernel_accept = apply_identity(identity, present, fifo, state)
            kernel_times[index] = time.perf_counter_ns() - started
            started = time.perf_counter_ns()
            key = fill_dedup_key(fill)
            python_accept = key not in router._seen_fill_ids and not router._is_legacy_fill_duplicate(fill)
            if python_accept:
                router._register_fill_dedup_key(key)
            python_times[index] = time.perf_counter_ns() - started
            mismatches += kernel_accept != python_accept
        print(f"callbacks={args.count} mismatches={mismatches} scope=dedup_decision_only")
        for name, samples in (("kernel_call", kernel_times), ("python_router_dedup", python_times)):
            p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99]) / 1_000
            print(f"{name}_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
        if mismatches:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
