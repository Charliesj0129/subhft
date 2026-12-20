"""Compare the unwired integer-key primitive with the Python dedup store.

This is an offline experiment, not a production shadow or a replacement for
persistence, eviction, shared ownership, or string-to-integer identity mapping.
Collisions deliberately reveal cases the primitive refuses but Python accepts.
"""

from __future__ import annotations

import argparse
import time

import numpy as np

from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.hotpath.order_gate import CAPACITY, DUPLICATE, RESERVED, check_or_reserve


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--collision-every", type=int, default=97)
    args = parser.parse_args()
    if args.samples < 1 or args.collision_every < 0:
        parser.error("samples must be positive and collision-every nonnegative")

    capacity = 128
    keys = np.zeros(capacity, dtype=np.int64)
    check_or_reserve(np.zeros(1, dtype=np.int64), 1)
    python_store = IdempotencyStore(window_size=1024, persist_enabled=False)
    kernel_times = np.empty(args.samples, dtype=np.int64)
    python_times = np.empty(args.samples, dtype=np.int64)
    mismatches = capacity_refusals = 0
    for i in range(args.samples):
        key = i % 64 + 1
        if args.collision_every and i % args.collision_every == 0:
            key += capacity

        python_key = str(key)
        start = time.perf_counter_ns()
        existing = python_store.check_or_reserve_protected(python_key)
        python_times[i] = time.perf_counter_ns() - start
        expected = RESERVED if existing is None else DUPLICATE
        start = time.perf_counter_ns()
        actual = check_or_reserve(keys, key)
        kernel_times[i] = time.perf_counter_ns() - start
        mismatches += actual != expected
        capacity_refusals += actual == CAPACITY

    for name, samples in (("python_store", python_times), ("kernel_python_call", kernel_times)):
        p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher")
        print(f"path={name} samples={args.samples} p50_ns={p50} p99_ns={p99} p99.99_ns={p9999}")
    print(
        f"scope=offline_integer_keys mismatches={mismatches} capacity_refusals={capacity_refusals} "
        f"collision_every={args.collision_every}"
    )
    if mismatches and not args.collision_every:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
