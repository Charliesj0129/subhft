"""Time the existing unwired compiled hotpath command ring writer.

This is not an end-to-end GatewayService dispatch benchmark. It uses a
single thread and immediately reclaims each ring slot; it excludes Python,
validation, deduplication, broker I/O, and contention.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import rdtsc, read_tsc
from hft_platform.hotpath.kernel import write_cmd
from hft_platform.hotpath.layout import CMD_KIND, CMD_PRICE, CMD_QTY, CMD_WIDTH, OP_NEW
from hft_platform.hotpath.order_gate import DUPLICATE, check_or_reserve
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL


@njit(cache=True, nogil=True)
def sample_writer(samples: np.ndarray, slots: np.ndarray, cursors: np.ndarray, globals_: np.ndarray) -> int:
    failed = 0
    mask = slots.shape[0] - 1
    for i in range(samples.size):
        start = rdtsc()
        accepted = write_cmd(
            slots, cursors, mask, globals_, OP_NEW, 0, 0, 1_000_000, 1, i, i, 123, 456, 0, 1_000_000, 0, 0, 0, 0
        )
        end = rdtsc()
        samples[i] = end - start
        failed += not accepted
        cursors[TAIL] = cursors[HEAD]
    return failed


@njit(cache=True, nogil=True)
def sample_idempotency(samples: np.ndarray, keys: np.ndarray) -> int:
    unexpected = 0
    for i in range(samples.size):
        start = rdtsc()
        result = check_or_reserve(keys, (i & 63) + 1)
        end = rdtsc()
        samples[i] = end - start
        unexpected += result != DUPLICATE
    return unexpected


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    slots = np.zeros((64, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)
    samples = np.empty(args.samples, dtype=np.int64)
    keys = np.zeros(64, dtype=np.int64)
    for key in range(1, 65):
        keys[key % keys.size] = key
    sample_writer(samples[:1], slots, cursors, globals_)
    sample_idempotency(samples[:1], keys)
    read_tsc()
    ns0 = time.perf_counter_ns()
    tsc0 = read_tsc()
    time.sleep(0.2)
    tsc1 = read_tsc()
    ns1 = time.perf_counter_ns()
    ns_per_cycle = (ns1 - ns0) / (tsc1 - tsc0)
    failures = sample_idempotency(samples, keys)
    p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher") * ns_per_cycle
    print(
        f"path=unwired_numba_idempotency_hit samples={args.samples} timer=rdtsc "
        f"ns_per_cycle={ns_per_cycle:.6f} p50_ns={p50:.2f} p99_ns={p99:.2f} "
        f"p99.99_ns={p9999:.2f} failed={failures}"
    )
    if failures:
        raise RuntimeError("idempotency check failed")
    failures = sample_writer(samples, slots, cursors, globals_)
    last = slots[(cursors[HEAD] - 1) & 63]
    if failures or last[CMD_KIND] != OP_NEW or last[CMD_PRICE] != 1_000_000 or last[CMD_QTY] != 1:
        raise RuntimeError("command writer correctness check failed")
    p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher") * ns_per_cycle
    print(
        f"path=unwired_numba_write_cmd samples={args.samples} timer=rdtsc "
        f"ns_per_cycle={ns_per_cycle:.6f} p50_ns={p50:.2f} p99_ns={p99:.2f} "
        f"p99.99_ns={p9999:.2f} failed={failures}"
    )


if __name__ == "__main__":
    main()
