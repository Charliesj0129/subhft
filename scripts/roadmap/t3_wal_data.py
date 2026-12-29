"""Deterministic five-level market data for the WAL measurements.

Two shapes bound the compression a delta format can reach. ``incremental`` rows change
one or two levels of a book between updates, as an exchange feed does. ``redrawn`` rows
draw every level again, so nothing repeats: the worst case for the format.
Prices are ClickHouse x1,000,000 integers, as the recorder's mapper writes them.
"""

import json
import os
import sys

import numpy as np
from numba import njit

from hft_platform.recorder.wal_segment import MarketColumns

SYMBOLS = 400
START_NS = 1_766_500_000_000_000_000


def instruments():
    rows = []
    for index in range(SYMBOLS):
        future = index % 4 == 0
        name = f"TXF{index:03d}" if future else f"{1101 + index}"
        kind = ("future", name[:3], 0, "", "2026-01-21") if future else ("stock", "", 0, "", "1970-01-01")
        for event in ("BidAsk", "Tick"):
            rows.append((name, "FUT" if future else "TSE", event, *kind))
    return rows


@njit(cache=True)
def _books(symbol, tick, redraw, draws, bp, bv, ap, av, price, volume, direction, counts):
    book = np.zeros((400, 21), dtype=np.int64)
    for s in range(400):
        book[s, 0] = 1000 + 37 * s
        for level in range(5):
            book[s, 1 + level] = 1 + (s * 7 + level * 13) % 900
            book[s, 6 + level] = 1 + (s * 11 + level * 17) % 900
    at = 0
    for row in range(len(symbol)):
        s = symbol[row]
        step = 50_000 * (1 + s % 20)
        draw = draws[row]
        if tick[row]:
            up = draw & 1
            price[row] = (book[s, 0] + up) * step
            volume[row] = 1 + (draw >> 1) % 20
            direction[row] = 1 if up else -1
            continue
        if redraw:
            book[s, 0] = 1000 + draw % 20_000
            for field in range(10):
                draw = draw * 6364136223846793005 + 1442695040888963407
                book[s, 1 + field] = 1 + ((draw >> 33) & 4095)
        else:
            if draw % 16 == 0:
                book[s, 0] += 1 if (draw >> 5) & 1 else -1
            book[s, 1 + (draw >> 8) % 10] = 1 + (draw >> 12) % 900
            if (draw >> 6) & 1:
                book[s, 1 + (draw >> 24) % 10] = 1 + (draw >> 28) % 900
        depth = 5 if (draw >> 40) % 50 else (draw >> 46) % 5
        for level in range(depth):
            bp[at + level] = (book[s, 0] - level) * step
            ap[at + level] = (book[s, 0] + 1 + level) * step
            bv[at + level] = book[s, 1 + level]
            av[at + level] = book[s, 6 + level]
        counts[row, :] = depth
        at += depth
    return at


def market_columns(rows: int, seed: int, shape: str = "incremental") -> MarketColumns:
    rng = np.random.default_rng(seed)
    symbol = np.minimum(rng.zipf(1.3, rows), SYMBOLS).astype(np.int64) - 1
    symbol = (symbol * 37) % SYMBOLS
    tick = rng.random(rows) < 0.2
    draws = rng.integers(0, 2**62, rows, dtype=np.int64)
    price, volume = np.zeros(rows, np.int64), np.zeros(rows, np.int64)
    direction, counts = np.zeros(rows, np.int8), np.zeros((rows, 4), np.uint8)
    levels = [np.empty(rows * 5, np.int64) for _ in range(4)]
    used = _books(symbol, tick, shape == "redrawn", draws, *levels, price, volume, direction, counts)
    exch = START_NS + np.cumsum(rng.integers(1, 200, rows)) * 1000
    return MarketColumns(
        instruments(),
        (symbol * 2 + tick).astype(np.uint32),
        exch,
        exch + rng.integers(200_000, 8_000_000, rows),
        np.arange(seed * 7 + 1, seed * 7 + 1 + rows, dtype=np.int64),
        price,
        volume,
        direction,
        counts,
        tuple(level[:used] for level in levels),
    )


def emit(**record) -> None:
    record["load"] = [round(value, 1) for value in os.getloadavg()]
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def quiet_logs() -> None:
    import logging

    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))


class NativeReader:
    """Read a ClickHouse Native block without using the code that writes it."""

    def __init__(self, payload: bytes | memoryview) -> None:
        self.payload = memoryview(payload)
        self.at = 0

    def varint(self) -> int:
        value = shift = 0
        while True:
            byte = self.payload[self.at]
            self.at += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
            shift += 7

    def text(self) -> str:
        size = self.varint()
        self.at += size
        return bytes(self.payload[self.at - size : self.at]).decode()

    def array(self, dtype: str, count: int) -> np.ndarray:
        values = np.frombuffer(self.payload, dtype=dtype, count=count, offset=self.at)
        self.at += values.nbytes
        return values

    def column(self, kind: str, rows: int):
        if kind == "Array(Int64)":
            ends = self.array("<u8", rows)
            return ends, self.array("<i8", int(ends[-1]))
        if kind != "LowCardinality(String)":
            return self.array({"Int64": "<i8", "UInt64": "<u8", "Int8": "i1", "Date": "<u2"}[kind], rows)
        _version, index_kind, keys = self.array("<u8", 3).tolist()
        names = [self.text() for _ in range(keys)]
        if self.array("<u8", 1)[0] != rows:
            raise ValueError("row count differs inside a column")
        return names, self.array(("u1", "<u2", "<u4")[index_kind & 255], rows)

    def block(self) -> tuple[int, dict]:
        columns, rows = self.varint(), self.varint()
        result = {}
        for _ in range(columns):
            name, kind = self.text(), self.text()
            result[name] = self.column(kind, rows)
        if self.at != len(self.payload):
            raise ValueError("bytes left after the block")
        return rows, result


def block_mismatches(payload: bytes | memoryview, source: MarketColumns) -> int:
    """Count columns of a delivered block that differ from the generated rows."""
    rows, block = NativeReader(payload).block()
    if rows != len(source) or len(block) != 18:
        return 18
    wrong = 0
    for position, name in ((0, "symbol"), (1, "exchange"), (2, "type"), (3, "instrument_type"), (4, "underlying")):
        names, index = block[name]
        expected = np.array([ident[position] for ident in source.idents], dtype=object)[source.code]
        wrong += not np.array_equal(np.array(names, dtype=object)[index], expected)
    names, index = block["option_right"]
    wrong += set(names) != {""} or bool(index.any())
    days = np.array([(np.datetime64(ident[7]) - np.datetime64("1970-01-01")).astype(int) for ident in source.idents])
    wrong += not np.array_equal(block["expiry"], days[source.code])
    wrong += bool(block["strike_scaled"].any())
    wrong += not np.array_equal(block["ingest_ts"], np.maximum(source.ingest_ts, source.exch_ts))
    for name in ("exch_ts", "price_scaled", "volume", "seq_no", "trade_direction"):
        wrong += not np.array_equal(block[name], getattr(source, name))
    for side, name in enumerate(("bids_price", "bids_vol", "asks_price", "asks_vol")):
        ends, levels = block[name]
        same = np.array_equal(np.diff(ends, prepend=np.uint64(0)), source.counts[:, side])
        wrong += not (same and np.array_equal(levels, source.levels[side]))
    return wrong
