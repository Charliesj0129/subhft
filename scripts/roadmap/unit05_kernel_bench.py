"""Measure bounded offline arithmetic kernels with CLOCK_MONOTONIC timestamps.

Each sample includes two clock calls; this is not a production service path.
The generated states are deliberately bounded to avoid int64 overflow.
"""

from __future__ import annotations

import argparse
import ctypes

import numpy as np
from numba import njit
from unit05_simulator import step

_CLOCK = ctypes.CDLL(None).clock_gettime
_CLOCK.argtypes = (ctypes.c_int, ctypes.c_void_p)
_CLOCK.restype = ctypes.c_int


@njit(nogil=True)
def measure(mode, samples):
    before = np.empty(2, dtype=np.int64)
    after = np.empty(2, dtype=np.int64)
    qty = avg = pnl = fees = exposure = marked = checksum = 0
    for i in range(len(samples)):
        side_qty = 1 if i % 2 == 0 else -1
        price = 1_000_000 + i % 1_001
        if _CLOCK(1, before.ctypes) != 0:
            return -1
        if mode == 0:
            qty, avg, pnl, fees = step(qty, avg, pnl, fees, side_qty, price, 1, 10)
            value = qty + avg + pnl + fees
        elif mode == 1:
            qty += side_qty
            new_marked = abs(qty) * price * 10
            exposure += new_marked - marked
            marked = new_marked
            value = exposure
        else:
            value = (price - 1_000_000) * side_qty * 10
        if _CLOCK(1, after.ctypes) != 0:
            return -1
        samples[i] = (after[0] - before[0]) * 1_000_000_000 + after[1] - before[1]
        checksum ^= value
    return checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("position", "exposure", "mtm"))
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    mode = ("position", "exposure", "mtm").index(args.mode)
    measure(mode, np.empty(1, dtype=np.int64))
    samples = np.empty(args.count, dtype=np.int64)
    checksum = measure(mode, samples)
    if checksum == -1 or np.any(samples < 0):
        raise SystemExit("clock failure or negative sample")
    samples.sort()
    print(
        f"mode={args.mode} samples={args.count} timer=clock_monotonic "
        f"p50_ns={samples[args.count // 2]} p99_ns={samples[args.count * 99 // 100]} "
        f"p99_99_ns={samples[args.count * 9999 // 10000]} checksum={checksum}"
    )


if __name__ == "__main__":
    main()
