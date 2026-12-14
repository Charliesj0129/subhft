"""Race a one-way kernel HALT signal across two real threads.

This exercises the standalone atomic word, not StormGuard, the durable kill
switch, broker dispatch, or process crashes. Each round uses a fresh logical
session; reset occurs only after the observer acknowledges the previous round.
"""

from __future__ import annotations

import argparse
import threading
import time

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import cpu_relax, load_acquire, store_release
from hft_platform.hotpath.unit08_halt import is_halted, raise_halt


@njit(nogil=True)
def producer(control, count):
    for sequence in range(1, count + 1):
        while load_acquire(control, 24) != sequence - 1:
            cpu_relax()
        store_release(control, 0, 0)
        store_release(control, 8, sequence)
        raise_halt(control)
        store_release(control, 16, sequence)


@njit(nogil=True)
def observer(control, count, results):
    before = 0
    failures = 0
    for sequence in range(1, count + 1):
        while load_acquire(control, 8) != sequence:
            cpu_relax()
        if not is_halted(control):
            before += 1
        while load_acquire(control, 16) != sequence:
            cpu_relax()

        if not is_halted(control):
            failures += 1
        store_release(control, 24, sequence)
    results[0] = failures
    results[1] = before


def run(count: int) -> tuple[int, int, float]:
    control = np.zeros(32, dtype=np.int64)
    results = np.zeros(2, dtype=np.int64)
    threads = [
        threading.Thread(target=producer, args=(control, count)),
        threading.Thread(target=observer, args=(control, count, results)),
    ]
    start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return int(results[0]), int(results[1]), time.perf_counter() - start


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--races", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.races < 1:
        parser.error("races must be positive")
    run(1)
    failures, before, elapsed = run(args.races)
    print(f"races={args.races} post_halt_failures={failures} observed_before_halt={before} elapsed_s={elapsed:.3f}")
    print(f"linear_projection_1e9_minutes={elapsed * 1_000_000_000 / args.races / 60:.2f}")
    print("Two real threads, standalone atomic signal; no Python service, durable latch, or broker.")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
