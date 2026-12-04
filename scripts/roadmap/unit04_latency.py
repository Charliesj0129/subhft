#!/usr/bin/env python3
"""Measure existing Python execution components, without a broker or recorder.

The async position path is the one the router calls, including its thread hop.
This is a component benchmark, not an end-to-end router throughput claim.
"""

import argparse
import asyncio
import time

import numpy as np

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.positions import PositionStore


async def measure(samples: int) -> None:
    normalizer = ExecutionNormalizer()
    store = PositionStore()
    raw = RawExecEvent(
        topic="deal",
        data={
            "ordno": "test-order",
            "code": "TEST",
            "action": "Buy",
            "price": 100,
            "quantity": 1,
            "account_id": "test-account",
            "custom_field": "test-strategy",
            "seqno": "test-fill",
            "ts": 1_000_000_000,
        },
        ingest_ts_ns=1_000_000_000,
    )
    fill = normalizer.normalize_fill(raw)
    if fill is None or fill.price != 1_000_000:
        raise RuntimeError("benchmark fill normalization failed")
    await store.on_fill_async(fill)
    normalize_ns = np.empty(samples, dtype=np.int64)
    position_ns = np.empty(samples, dtype=np.int64)
    started = time.perf_counter_ns()
    for index in range(samples):
        t0 = time.perf_counter_ns()
        event = normalizer.normalize_fill(raw)
        t1 = time.perf_counter_ns()
        if event is None:
            raise RuntimeError("normalization returned no fill")
        delta = await store.on_fill_async(event)
        t2 = time.perf_counter_ns()
        normalize_ns[index] = t1 - t0
        position_ns[index] = t2 - t1
    elapsed = (time.perf_counter_ns() - started) / 1_000_000_000
    if delta.net_qty != samples + 1:
        raise RuntimeError("position count does not match processed fills")
    print(f"samples={samples} timer=time.perf_counter_ns elapsed_s={elapsed:.3f}")
    for label, values in (("normalize", normalize_ns), ("async_position", position_ns)):
        p50, p99, p9999 = np.percentile(values, [50, 99, 99.99]) / 1_000
        print(f"{label}_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
    print(f"component_pairs_per_s={samples / elapsed:.1f} final_net_qty={delta.net_qty}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    asyncio.run(measure(args.samples))


if __name__ == "__main__":
    main()
