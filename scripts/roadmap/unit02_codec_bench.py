"""Measure the existing packed-ring row codec; this is not an event ABI test.

The timing includes Python calls and perf_counter_ns overhead.  It does not
measure string/contract identity mapping or any live-service end-to-end path.
"""

import argparse
import struct
from time import perf_counter_ns

import numpy as np

from hft_platform.hotpath.ingest import _ROW
from hft_platform.hotpath.layout import EVENT_WIDTH


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    values = tuple(range(EVENT_WIDTH))
    expected = b"".join(value.to_bytes(8, "little", signed=True) for value in values)
    storage = bytearray(_ROW.size)
    _ROW.pack_into(storage, 0, *values)
    assert bytes(storage) == expected
    assert _ROW.unpack_from(storage) == tuple(
        int.from_bytes(expected[offset : offset + 8], "little", signed=True) for offset in range(0, len(expected), 8)
    )
    encode = np.empty(args.samples, dtype=np.int64)
    decode = np.empty(args.samples, dtype=np.int64)
    pack = _ROW.pack_into
    unpack = _ROW.unpack_from
    for i in range(args.samples):
        start = perf_counter_ns()
        pack(storage, 0, *values)
        encode[i] = perf_counter_ns() - start
        start = perf_counter_ns()
        decoded = unpack(storage)
        decode[i] = perf_counter_ns() - start
        if decoded != values:
            raise AssertionError(f"row mismatch at {i}")
    print(f"samples={args.samples} bytes={len(storage)} format={struct.Struct(_ROW.format).format}")
    for name, timings in (("encode", encode), ("decode", decode)):
        p50, p99, p9999 = np.percentile(timings, [50, 99, 99.99])
        print(f"{name} ns: P50={p50:.0f} P99={p99:.0f} P99.99={p9999:.0f}")


if __name__ == "__main__":
    main()
