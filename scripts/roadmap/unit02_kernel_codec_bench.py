"""Time fixed-width row encoding/decoding with CLOCK_MONOTONIC in Numba.

Clock sampling overhead is included. Buffers are reused and already int64-aligned;
symbol mapping, validation, and Python/service costs are excluded. Byte order
is verified independently using Python's struct and int.to_bytes.
"""

import argparse
import ctypes
import struct
import sys
from time import perf_counter

import numpy as np
from numba import njit

from hft_platform.hotpath.layout import EVENT_WIDTH
from hft_platform.hotpath.unit02_codec import decode_row, encode_row

_clock = ctypes.CDLL(None).clock_gettime
_clock.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_long))
_clock.restype = ctypes.c_int


@njit(nogil=True)
def measure(samples):
    source = np.arange(EVENT_WIDTH, dtype=np.int64)
    encoded = np.empty(EVENT_WIDTH, dtype=np.int64)
    decoded = np.empty(EVENT_WIDTH, dtype=np.int64)
    start = np.empty(2, dtype=np.int64)
    end = np.empty(2, dtype=np.int64)
    enc_times = np.empty(samples, dtype=np.int64)
    dec_times = np.empty(samples, dtype=np.int64)
    errors = 0
    for i in range(samples):
        source[i % EVENT_WIDTH] = i
        errors += _clock(1, start.ctypes) != 0
        encode_row(source, encoded)
        errors += _clock(1, end.ctypes) != 0
        enc_times[i] = (end[0] - start[0]) * 1_000_000_000 + end[1] - start[1]
        errors += _clock(1, start.ctypes) != 0
        decode_row(encoded, decoded)
        errors += _clock(1, end.ctypes) != 0
        dec_times[i] = (end[0] - start[0]) * 1_000_000_000 + end[1] - start[1]
        for j in range(EVENT_WIDTH):
            errors += decoded[j] != source[j]
    return enc_times, dec_times, errors


@njit(nogil=True)
def verify_oracle(samples):
    source = np.empty(EVENT_WIDTH, dtype=np.int64)
    encoded = np.empty(EVENT_WIDTH, dtype=np.int64)
    oracle_bytes = np.empty(EVENT_WIDTH * 8, dtype=np.uint8)
    oracle_words = oracle_bytes.view(np.int64)
    decoded = np.empty(EVENT_WIDTH, dtype=np.int64)
    encoded_bytes = encoded.view(np.uint8)
    state = np.uint64(0x9E3779B97F4A7C15)
    errors = 0
    for _ in range(samples):
        for i in range(EVENT_WIDTH):
            state ^= state << np.uint64(13)
            state ^= state >> np.uint64(7)
            state ^= state << np.uint64(17)
            source[i] = np.int64(state)
            for byte in range(8):
                oracle_bytes[i * 8 + byte] = (state >> np.uint64(8 * byte)) & np.uint64(255)
        encode_row(source, encoded)
        for i in range(EVENT_WIDTH * 8):
            errors += encoded_bytes[i] != oracle_bytes[i]
        decode_row(oracle_words, decoded)
        for i in range(EVENT_WIDTH):
            errors += decoded[i] != source[i]
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1 or sys.byteorder != "little":
        parser.error("samples must be positive and host must be little-endian")
    values = np.array([-(1 << 63), (1 << 63) - 1, *range(EVENT_WIDTH - 2)], dtype=np.int64)
    encoded = np.empty_like(values)
    decoded = np.empty_like(values)
    encode_row(values, encoded)
    expected = b"".join(int(value).to_bytes(8, "little", signed=True) for value in values)
    if encoded.tobytes() != expected or encoded.tobytes() != struct.pack(f"<{EVENT_WIDTH}q", *values):
        raise AssertionError("encoding differs from byte oracle")
    decode_row(encoded, decoded)
    if tuple(decoded) != struct.unpack(f"<{EVENT_WIDTH}q", expected):
        raise AssertionError("decoding differs from byte oracle")
    measure(1)
    enc, dec, errors = measure(args.samples)
    print(f"samples={args.samples} bytes={len(expected)} mismatches={errors} clock=CLOCK_MONOTONIC")
    for name, times in (("encode", enc), ("decode", dec)):
        p50, p99, p9999 = np.percentile(times, [50, 99, 99.99])
        print(f"{name} ns: P50={p50:.0f} P99={p99:.0f} P99.99={p9999:.0f}")
    if errors:
        raise SystemExit(1)
    verify_oracle(1)
    start = perf_counter()
    errors = verify_oracle(args.samples)
    print(f"byte_oracle_rows={args.samples} mismatches={errors} seconds={perf_counter() - start:.3f}")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
