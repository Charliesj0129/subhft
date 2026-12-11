#!/usr/bin/env python3
"""Time decoded integer normalization inside a nogil loop, with a Python oracle.

Linux CLOCK_MONOTONIC is read on both sides of every kernel call; timings include
clock overhead. Callback decoding, identity resolution and event creation are
outside the timed kernel. This is an offline benchmark, not live wiring.
"""

import argparse
import ctypes
import sys

import numpy as np
from numba import njit

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.hotpath.unit04_normalize import normalize_integer_fill

if sys.platform != "linux":
    raise RuntimeError("this benchmark requires Linux CLOCK_MONOTONIC")

_clock_gettime = ctypes.CDLL(None).clock_gettime
_clock_gettime.argtypes = [ctypes.c_int, ctypes.c_void_p]
_clock_gettime.restype = ctypes.c_int


@njit(nogil=True)
def measure(decoded, expected, times):
    output = np.zeros(4, dtype=np.int64)
    before = np.zeros(2, dtype=np.int64)
    after = np.zeros(2, dtype=np.int64)
    errors = 0
    for index in range(len(times)):
        case = index % len(decoded)
        if _clock_gettime(1, before.ctypes.data) != 0:
            return -1
        accepted = normalize_integer_fill(output, decoded[case])
        if _clock_gettime(1, after.ctypes.data) != 0:
            return -1
        times[index] = (after[0] - before[0]) * 1_000_000_000 + after[1] - before[1]
        if not accepted:
            errors += 1
        else:
            for field in range(4):
                if output[field] != expected[case, field]:
                    errors += 1
                    break
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    normalizer = ExecutionNormalizer()
    decoded = np.array(
        [
            [100, 1, 0, 1_700_000_000_000_000_001, 10_000],
            [101, 2, 1, 1_700_000_000_000_000_002, 10_000],
        ],
        dtype=np.int64,
    )
    expected = np.empty((len(decoded), 4), dtype=np.int64)
    for index, (price, qty, side, ts, _scale) in enumerate(decoded):
        payload = {
            "ordno": "synthetic-order",
            "code": "TEST",
            "action": "Buy" if side == 0 else "Sell",
            "price": int(price),
            "quantity": int(qty),
            "account_id": "synthetic-account",
            "custom_field": "synthetic-strategy",
            "seqno": "synthetic-fill",
            "ts": int(ts),
        }
        fill = normalizer.normalize_fill(RawExecEvent("deal", payload, 1))
        if fill is None:
            raise RuntimeError("Python oracle rejected the callback")
        expected[index] = (fill.price, fill.qty, int(fill.side), fill.match_ts_ns)
    measure(decoded, expected, np.empty(1, dtype=np.int64))
    times = np.empty(args.samples, dtype=np.int64)
    mismatches = measure(decoded, expected, times)
    if mismatches < 0 or np.any(times < 0):
        raise RuntimeError("CLOCK_MONOTONIC failed or moved backward")
    p50, p99, p9999 = np.percentile(times, [50, 99, 99.99]) / 1_000
    print(f"samples={args.samples} mismatches={mismatches} scope=decoded_integer_fields_only clock=monotonic")
    print(f"nogil_kernel_us p50={p50:.3f} p99={p99:.3f} p99.99={p9999:.3f}")
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
