"""Compare synthetic ticks through the Python normalizer and packed-ring ingest.

This is an offline diagnostic, not live shadow mode. It compares only fields
represented in both tick paths; symbol identity is mapped to numeric ID 0.
The clock is frozen for equal timestamps. Latencies include Python overhead.
"""

import argparse
import struct
import tempfile
from pathlib import Path
from time import perf_counter_ns

import numpy as np

from hft_platform.core import timebase
from hft_platform.events import TickEvent
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer
from hft_platform.hotpath import layout as layout
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.ring import SpscRing, ring_release
from hft_platform.hotpath.unit02_codec import decode_row, encode_row
from hft_platform.hotpath.unit02_schema import valid_packed_event


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=10000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    timestamp = 1_700_000_000_000_000_000
    timebase.now_ns = lambda: timestamp
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "symbols.yaml"
        path.write_text("symbols:\n  - code: '2330'\n    price_scale: 10000\n")
        normalizer = MarketDataNormalizer(str(path))
        ring = SpscRing(8, layout.EVENT_WIDTH)
        packer = QuotePacker(ring, {"2330": 0}, [10000])

        assert packer.push_tick("2330", timestamp, 100, 1)
        assert valid_packed_event(ring.slots[0])
        ring_release(ring.cursors, ring.head())
        normalizer.normalize_tick({"code": "2330", "ts": timestamp, "close": 100, "volume": 1})
        normalizer_ns = np.empty(args.samples, dtype=np.int64)
        packed_ns = np.empty(args.samples, dtype=np.int64)
        validation_ns = np.empty(args.samples, dtype=np.int64)
        codec_ns = np.empty(args.samples, dtype=np.int64)
        encoded = np.empty(layout.EVENT_WIDTH, dtype=np.int64)
        decoded = np.empty_like(encoded)
        encode_row(ring.slots[0], encoded)
        decode_row(encoded, decoded)
        mismatches = 0
        for i in range(args.samples):
            price = 100 + i % 100
            volume = i % 1000
            payload = {"code": "2330", "ts": timestamp, "close": price, "volume": volume}
            start = perf_counter_ns()
            event = normalizer.normalize_tick(payload)
            normalizer_ns[i] = perf_counter_ns() - start
            start = perf_counter_ns()
            accepted = packer.push_tick("2330", timestamp, price, volume)
            packed_ns[i] = perf_counter_ns() - start
            if not accepted or not isinstance(event, TickEvent):
                mismatches += 1
                continue
            row = ring.slots[(ring.head() - 1) & ring.mask]
            start = perf_counter_ns()
            valid = valid_packed_event(row)
            validation_ns[i] = perf_counter_ns() - start
            start = perf_counter_ns()
            encode_row(row, encoded)
            decode_row(encoded, decoded)
            codec_ns[i] = perf_counter_ns() - start
            if (
                not valid
                or encoded.tobytes() != struct.pack(f"<{layout.EVENT_WIDTH}q", *row)
                or not np.array_equal(decoded, row)
                or row[layout.EV_KIND] != layout.KIND_TICK
                or row[layout.EV_SYM] != 0
                or row[layout.EV_LAST_PX] != event.price
                or row[layout.EV_LAST_QTY] != event.volume
                or row[layout.EV_EXCH_TS] != event.meta.source_ts
                or row[layout.EV_LOCAL_TS] != event.meta.local_ts
            ):
                mismatches += 1
            ring_release(ring.cursors, ring.head())
        print(f"samples={args.samples} mismatches={mismatches}")
        for name, timings in (
            ("python", normalizer_ns),
            ("packed", packed_ns),
            ("validator", validation_ns),
            ("codec_roundtrip", codec_ns),
        ):
            p50, p99, p9999 = np.percentile(timings, [50, 99, 99.99])
            print(f"{name} ns: P50={p50:.0f} P99={p99:.0f} P99.99={p9999:.0f}")
        if mismatches:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
