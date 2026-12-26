"""Checksummed binary WAL segment for ``hft.market_data`` rows.

Durable bandwidth, not CPU, limits a WAL that has to hold five-level books: a
fixed-width row is about 200 bytes. Consecutive rows of one instrument differ in a
few fields, so a row is stored as a mask of changed fields and the varint
differences from that instrument's previous row in the same segment.

File layout::

    magic (8) | header length (u32 LE) | header JSON | payload | SHA-256 (32)

The digest covers every byte before it. A torn, truncated, extended or altered file
fails it and is refused as a whole, exactly like a damaged JSON batch. The header
holds a segment identity, so two genuine batches with equal rows have different
digests while copies of one file share one: the digest is also the replay
deduplication key.

Only rows whose replay is fully determined by the stored values are representable.
Anything else raises ``SegmentUnsupported`` and stays on the JSON path.
"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import chain
from operator import itemgetter
from typing import Any

import numpy as np
from numba import njit

from hft_platform.recorder._loader_common import SEGMENT_SUFFIX
from hft_platform.utils import jsonfast

__all__ = [
    "IDENT_FIELDS",
    "MAX_DEPTH",
    "MAX_IDENTS",
    "MAX_SEGMENT_ROWS",
    "SEGMENT_SUFFIX",
    "SIDE_FIELDS",
    "MarketColumns",
    "SegmentCorrupt",
    "SegmentUnsupported",
    "VerifiedSegment",
    "columns_from_lists",
    "columns_from_rows",
    "decode_segment",
    "encode_segment",
    "expiry_day",
    "fill_arrays",
    "rows_from_columns",
    "verify_segment",
    "warm_up",
]

MAGIC = b"HFTWALB1"
MAX_DEPTH = 5
MAX_SEGMENT_ROWS = 524_288
MAX_IDENTS = 65_535
DIGEST_BYTES = 32

IDENT_FIELDS = (
    "symbol",
    "exchange",
    "type",
    "instrument_type",
    "underlying",
    "strike_scaled",
    "option_right",
    "expiry",
)
SIDE_FIELDS = ("bids_price", "bids_vol", "asks_price", "asks_vol")
_ROW_FIELDS = frozenset(
    (*IDENT_FIELDS, *SIDE_FIELDS, "exch_ts", "ingest_ts", "price_scaled", "volume", "seq_no", "trade_direction")
)
_REQUIRED_FIELDS = tuple(sorted(_ROW_FIELDS - {"trade_direction"}))
_REQUIRED_VALUES = itemgetter(*_REQUIRED_FIELDS)
_PREFIX = struct.Struct("<8sI")
_FIXED_STATE = 4
_STATE_WIDTH = _FIXED_STATE + 4 * MAX_DEPTH
_MAX_ROW_BYTES = 3 + 10 * (4 + _STATE_WIDTH)
_LAST_CLICKHOUSE_DAY = 65_535


class SegmentUnsupported(ValueError):
    """These rows cannot be stored losslessly in this format; use the JSON path."""


class SegmentCorrupt(ValueError):
    """The file is not a complete, unaltered segment."""


def _four[T](values: Iterable[T]) -> tuple[T, T, T, T]:
    """One value per book side; any other number raises ValueError."""
    bid_price, bid_volume, ask_price, ask_volume = values
    return bid_price, bid_volume, ask_price, ask_volume


@dataclass(frozen=True, slots=True)
class MarketColumns:
    """Market data rows as arrays; level arrays are concatenated in row order."""

    idents: list[tuple[Any, ...]]
    code: np.ndarray
    exch_ts: np.ndarray
    ingest_ts: np.ndarray
    seq_no: np.ndarray
    price_scaled: np.ndarray
    volume: np.ndarray
    trade_direction: np.ndarray
    counts: np.ndarray
    levels: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]

    def __len__(self) -> int:
        return len(self.code)

    def slice(self, start: int, stop: int) -> MarketColumns:
        before = self.counts[:start].sum(axis=0, dtype=np.int64)
        inside = self.counts[start:stop].sum(axis=0, dtype=np.int64)
        levels = _four(self.levels[side][before[side] : before[side] + inside[side]] for side in range(4))
        return MarketColumns(
            self.idents,
            self.code[start:stop],
            self.exch_ts[start:stop],
            self.ingest_ts[start:stop],
            self.seq_no[start:stop],
            self.price_scaled[start:stop],
            self.volume[start:stop],
            self.trade_direction[start:stop],
            self.counts[start:stop],
            levels,
        )


@dataclass(frozen=True, slots=True)
class VerifiedSegment:
    """A file whose digest matched; the digest identifies it, the payload is still encoded."""

    rows: int
    level_totals: tuple[int, int, int, int]
    idents: list[tuple[Any, ...]]
    price_unit: int
    time_unit: int
    payload: np.ndarray
    content_hash: str


@njit(cache=True, nogil=True, inline="always")
def _put(out, pos, value):
    while value >= np.uint64(128):
        out[pos] = np.uint8((value & np.uint64(127)) | np.uint64(128))
        value >>= np.uint64(7)
        pos += 1
    out[pos] = np.uint8(value)
    return pos + 1


@njit(cache=True, nogil=True, inline="always")
def _zigzag(value):
    return np.uint64((value << 1) ^ (value >> 63))


@njit(cache=True, nogil=True, inline="always")
def _unzigzag(value):
    return np.int64(value >> np.uint64(1)) ^ -np.int64(value & np.uint64(1))


@njit(cache=True, nogil=True, inline="always")
def _get(data, pos):
    """Read one varint; a negative position reports a stream that ran out and stays negative."""
    result = np.uint64(0)
    shift = np.uint64(0)
    while 0 <= pos < len(data) and shift < np.uint64(64):
        byte = np.uint64(data[pos])
        pos += 1
        result |= (byte & np.uint64(127)) << shift
        if byte < np.uint64(128):
            return result, pos
        shift += np.uint64(7)
    return result, -1


@njit(cache=True, nogil=True)
def _multiple_of_10000(values):
    for value in values:
        if value % 10_000 != 0 or value > 2**61 or value < -(2**61):
            return False
    return True


@njit(cache=True, nogil=True)
def _multiple_of_1000(values):
    for value in values:
        if value % 1_000 != 0 or value > 2**61 or value < -(2**61):
            return False
    return True


@njit(cache=True, nogil=True)
def _encode_rows(
    code, exch, ingest, seq, price, volume, direction, counts, bp, bv, ap, av, state, price_unit, time_unit, out
):
    pos = 0
    previous_exch = np.int64(0)
    previous_seq = np.int64(0)
    cursor = np.zeros(4, dtype=np.int64)
    for row in range(len(code)):
        ident = np.int64(code[row])
        pos = _put(out, pos, np.uint64(ident))
        pos = _put(out, pos, _zigzag((exch[row] - previous_exch) // time_unit))
        pos = _put(out, pos, _zigzag(ingest[row] - exch[row]))
        pos = _put(out, pos, _zigzag(seq[row] - previous_seq))
        previous_exch = exch[row]
        previous_seq = seq[row]
        mask_at = pos
        pos += 3
        mask = 0
        depths = (
            np.int64(counts[row, 0])
            | np.int64(counts[row, 1]) << 3
            | np.int64(counts[row, 2]) << 6
            | np.int64(counts[row, 3]) << 9
        )
        if price[row] != state[ident, 0]:
            mask |= 1
            pos = _put(out, pos, _zigzag((price[row] - state[ident, 0]) // price_unit))
            state[ident, 0] = price[row]
        if volume[row] != state[ident, 1]:
            mask |= 2
            pos = _put(out, pos, _zigzag(volume[row] - state[ident, 1]))
            state[ident, 1] = volume[row]
        if direction[row] != state[ident, 2]:
            mask |= 4
            pos = _put(out, pos, _zigzag(np.int64(direction[row]) - state[ident, 2]))
            state[ident, 2] = direction[row]
        if depths != state[ident, 3]:
            mask |= 8
            pos = _put(out, pos, np.uint64(depths))
            state[ident, 3] = depths
        for side in range(4):
            start = cursor[side]
            depth = np.int64(counts[row, side])
            flat = bp if side == 0 else bv if side == 1 else ap if side == 2 else av
            unit = price_unit if side % 2 == 0 else 1
            field = 4 + 5 * side
            for level in range(depth):
                value = flat[start + level]
                if value != state[ident, field + level]:
                    mask |= 1 << (field + level)
                    pos = _put(out, pos, _zigzag((value - state[ident, field + level]) // unit))
                    state[ident, field + level] = value
            cursor[side] = start + depth
        out[mask_at] = np.uint8(mask & 255)
        out[mask_at + 1] = np.uint8((mask >> 8) & 255)
        out[mask_at + 2] = np.uint8(mask >> 16)
    return pos


@njit(cache=True, nogil=True)
def _decode_rows(
    data, code, exch, ingest, seq, price, volume, direction, ends, bp, bv, ap, av, state, price_unit, time_unit
):
    """Fill the arrays; False when the stream does not describe exactly these rows.

    ``ends`` receives the running level totals of each side, which is how ClickHouse
    describes array columns.
    """
    pos = 0
    previous_exch = np.int64(0)
    previous_seq = np.int64(0)
    cursor = np.zeros(4, dtype=np.int64)
    for row in range(len(code)):
        raw, pos = _get(data, pos)
        if pos < 0 or raw >= np.uint64(len(state)):
            return False
        ident = np.int64(raw)
        code[row] = ident
        raw, pos = _get(data, pos)
        previous_exch += _unzigzag(raw) * time_unit
        exch[row] = previous_exch
        raw, pos = _get(data, pos)
        ingest[row] = previous_exch + _unzigzag(raw)
        raw, pos = _get(data, pos)
        if pos < 0 or pos + 3 > len(data):
            return False
        previous_seq += _unzigzag(raw)
        seq[row] = previous_seq
        mask = np.int64(data[pos]) | np.int64(data[pos + 1]) << 8 | np.int64(data[pos + 2]) << 16
        pos += 3
        for field in range(3):
            if mask & (1 << field):
                raw, pos = _get(data, pos)
                state[ident, field] += _unzigzag(raw) * (price_unit if field == 0 else 1)
        if mask & 8:
            raw, pos = _get(data, pos)
            state[ident, 3] = np.int64(raw & np.uint64(4095))
        price[row] = state[ident, 0]
        volume[row] = state[ident, 1]
        direction[row] = state[ident, 2]
        depths = state[ident, 3]
        for side in range(4):
            depth = (depths >> (3 * side)) & 7
            flat = bp if side == 0 else bv if side == 1 else ap if side == 2 else av
            unit = price_unit if side % 2 == 0 else 1
            start = cursor[side]
            field = 4 + 5 * side
            if depth > 5 or start + depth > len(flat):
                return False
            for level in range(depth):
                if mask & (1 << (field + level)):
                    raw, pos = _get(data, pos)
                    state[ident, field + level] += _unzigzag(raw) * unit
                flat[start + level] = state[ident, field + level]
            ends[side][row] = start + depth
            cursor[side] = start + depth
    complete = pos == len(data)
    return complete and cursor[0] == len(bp) and cursor[1] == len(bv) and cursor[2] == len(ap) and cursor[3] == len(av)


def expiry_day(value: object) -> int:
    """Days since 1970-01-01, reading malformed dates as the epoch like the JSON path."""
    from hft_platform.recorder._loader_batch import _to_date

    return (_to_date(value) - date(1970, 1, 1)).days


def _integers(name: str, values: Sequence[Any], low: int, high: int) -> np.ndarray:
    """Pack integers; ``struct`` refuses floats, text and None instead of truncating them."""
    try:
        packed = np.frombuffer(struct.pack(f"{len(values)}q", *values), dtype=np.int64)
    except struct.error as exc:
        raise SegmentUnsupported(f"{name} is not a column of 64-bit integers") from exc
    if len(packed) and (packed.min() < low or packed.max() > high):
        raise SegmentUnsupported(f"{name} is outside {low}..{high}")
    return packed


def _normalize_ident(ident: tuple[Any, ...]) -> tuple[Any, ...]:
    *texts, strike, option_right, expiry = ident
    if isinstance(expiry, date):
        expiry = expiry.isoformat()
    if any(type(value) is not str for value in (*texts, option_right, expiry)):
        raise SegmentUnsupported("instrument fields are not text")
    if type(strike) is not int or not -(2**63) <= strike < 2**63:
        raise SegmentUnsupported("strike_scaled is not a 64-bit integer")
    if not 0 <= expiry_day(expiry) <= _LAST_CLICKHOUSE_DAY:
        raise SegmentUnsupported("expiry is outside the ClickHouse Date range")
    return (*texts, strike, option_right, expiry)


def columns_from_lists(names: Sequence[str], values: Sequence[Sequence[Any]], rows: int) -> MarketColumns:
    """Convert recorder columns, refusing any value the replay would have to interpret."""
    given = dict(zip(names, values, strict=True))
    if len(given) != len(names) or not given.keys() <= _ROW_FIELDS:
        raise SegmentUnsupported("unexpected market data columns")
    if len(_ROW_FIELDS - given.keys() - {"trade_direction"}) or any(len(column) != rows for column in values):
        raise SegmentUnsupported("incomplete market data columns")
    int64 = (-(2**63), 2**63 - 1)
    codes: dict[tuple[Any, ...], int] = {}
    try:
        idents = zip(*(given[name] for name in IDENT_FIELDS), strict=True)
        code = np.fromiter((codes.setdefault(ident, len(codes)) for ident in idents), dtype=np.uint32, count=rows)
        counts = np.empty((rows, 4), dtype=np.uint8)
        levels = []
        for side, name in enumerate(SIDE_FIELDS):
            if not set(map(type, given[name])) <= {list, tuple}:
                raise SegmentUnsupported(f"{name} is not a list column")
            lengths = np.fromiter(map(len, given[name]), dtype=np.int64, count=rows)
            if rows and lengths.max() > MAX_DEPTH:
                raise SegmentUnsupported(f"{name} is deeper than {MAX_DEPTH} levels")
            counts[:, side] = lengths
            levels.append(_integers(name, list(chain.from_iterable(given[name])), *int64))
    except TypeError as exc:
        raise SegmentUnsupported("unhashable instrument fields") from exc
    return MarketColumns(
        [_normalize_ident(ident) for ident in codes],
        code,
        _integers("exch_ts", given["exch_ts"], 1, int64[1]),
        _integers("ingest_ts", given["ingest_ts"], 1, int64[1]),
        _integers("seq_no", given["seq_no"], 0, int64[1]),
        _integers("price_scaled", given["price_scaled"], *int64),
        _integers("volume", given["volume"], *int64),
        _integers("trade_direction", given.get("trade_direction", [0] * rows), -128, 127).astype(np.int8),
        counts,
        _four(levels),
    )


def columns_from_rows(rows: Sequence[dict[str, Any]]) -> MarketColumns:
    """Convert mapped recorder rows; book rows omit ``trade_direction``, which replays as 0."""
    try:
        values = list(zip(*map(_REQUIRED_VALUES, rows), strict=True))
        values.append(tuple([row.get("trade_direction", 0) for row in rows]))
        extras = any(len(row) - ("trade_direction" in row) != len(_REQUIRED_FIELDS) for row in rows)
    except (AttributeError, KeyError, TypeError) as exc:
        raise SegmentUnsupported("row lacks the mapped market data fields") from exc
    if extras:
        raise SegmentUnsupported("row has fields this format does not store")
    return columns_from_lists((*_REQUIRED_FIELDS, "trade_direction"), values, len(rows))


def rows_from_columns(columns: MarketColumns) -> list[dict[str, Any]]:
    """Rebuild the rows the JSON path would have read back."""
    sides = []
    for side in range(4):
        flat = columns.levels[side].tolist()
        ends = np.cumsum(columns.counts[:, side], dtype=np.int64).tolist()
        sides.append([flat[start:end] for start, end in zip([0, *ends], ends, strict=False)])
    scalars = ("exch_ts", "ingest_ts", "price_scaled", "volume", "seq_no", "trade_direction")
    numbers = [getattr(columns, name).tolist() for name in scalars]
    rows = []
    for index, code in enumerate(columns.code.tolist()):
        row = dict(zip(IDENT_FIELDS, columns.idents[code], strict=True))
        row.update(zip(scalars, (column[index] for column in numbers), strict=True))
        row.update(zip(SIDE_FIELDS, (side[index] for side in sides), strict=True))
        rows.append(row)
    return rows


def encode_segment(columns: MarketColumns, segment_id: str) -> list[bytes | memoryview]:
    """Return the file as buffers to write in order; the last one is the digest."""
    rows = len(columns)
    if not 0 < rows <= MAX_SEGMENT_ROWS:
        raise SegmentUnsupported(f"a segment holds 1..{MAX_SEGMENT_ROWS} rows")
    if len(columns.idents) > MAX_IDENTS or int(columns.code.max()) >= len(columns.idents):
        raise SegmentUnsupported("instrument codes out of range")
    if int(columns.counts.max()) > MAX_DEPTH:
        raise SegmentUnsupported("book depth out of range")
    if tuple(map(len, columns.levels)) != tuple(columns.counts.sum(axis=0, dtype=np.int64)):
        raise SegmentUnsupported("level arrays do not match the level counts")
    prices = (columns.price_scaled, columns.levels[0], columns.levels[2])
    price_unit = 10_000 if all(map(_multiple_of_10000, prices)) else 1
    time_unit = 1_000 if _multiple_of_1000(columns.exch_ts) else 1
    out = np.empty(rows * _MAX_ROW_BYTES, dtype=np.uint8)
    size = _encode_rows(
        columns.code,
        columns.exch_ts,
        columns.ingest_ts,
        columns.seq_no,
        columns.price_scaled,
        columns.volume,
        columns.trade_direction,
        columns.counts,
        *columns.levels,
        np.zeros((len(columns.idents), _STATE_WIDTH), dtype=np.int64),
        price_unit,
        time_unit,
        out,
    )
    header = jsonfast.dumps(
        {
            "table": "market_data",
            "id": segment_id,
            "rows": rows,
            "levels": [len(side) for side in columns.levels],
            "price_unit": price_unit,
            "time_unit": time_unit,
            "payload": int(size),
            "idents": columns.idents,
        }
    )
    head = _PREFIX.pack(MAGIC, len(header)) + header
    payload = memoryview(out)[:size]
    digest = hashlib.sha256(head)
    digest.update(payload)
    return [head, payload, digest.digest()]


def warm_up() -> None:
    """Compile the encoder by writing one row."""
    row = dict.fromkeys(IDENT_FIELDS, "") | {name: [10_000] for name in SIDE_FIELDS}
    row |= {"strike_scaled": 0, "exch_ts": 1_000, "ingest_ts": 1_000, "price_scaled": 0, "volume": 0, "seq_no": 0}
    encode_segment(columns_from_rows([row]), "warm-up")


def verify_segment(blob: bytes) -> VerifiedSegment:
    """Check the digest and the header of a whole file, or raise ``SegmentCorrupt``."""
    if len(blob) < _PREFIX.size + DIGEST_BYTES or not blob.startswith(MAGIC):
        raise SegmentCorrupt("missing segment magic; possible truncation")
    view = memoryview(blob)
    digest = hashlib.sha256(view[:-DIGEST_BYTES])
    if digest.digest() != view[-DIGEST_BYTES:]:
        raise SegmentCorrupt("segment checksum mismatch")
    try:
        body = _PREFIX.size + _PREFIX.unpack_from(blob)[1]
        header = jsonfast.loads(blob[_PREFIX.size : body])
        totals = _four(map(int, header["levels"]))
        segment = VerifiedSegment(
            int(header["rows"]),
            totals,
            [tuple(ident) for ident in header["idents"]],
            int(header["price_unit"]),
            int(header["time_unit"]),
            np.frombuffer(blob, dtype=np.uint8, count=header["payload"], offset=body),
            digest.hexdigest(),
        )
        if header["table"] != "market_data" or body + len(segment.payload) + DIGEST_BYTES != len(blob):
            raise ValueError("header describes another file")
        if not 0 < segment.rows <= MAX_SEGMENT_ROWS:
            raise ValueError("row or level totals out of range")
        if any(not 0 <= total <= segment.rows * MAX_DEPTH for total in totals):
            raise ValueError("level totals out of range")
        if any(len(ident) != len(IDENT_FIELDS) for ident in segment.idents):
            raise ValueError("instrument fields out of range")
    except (KeyError, TypeError, ValueError) as exc:
        raise SegmentCorrupt(f"invalid segment structure: {exc}") from exc
    return segment


def fill_arrays(
    segment: VerifiedSegment,
    code: np.ndarray,
    numbers: Sequence[np.ndarray],
    direction: np.ndarray,
    ends: tuple[np.ndarray, ...],
    levels: Sequence[np.ndarray],
) -> None:
    """Decode into caller-owned arrays; ``numbers`` is exch, ingest, seq, price and volume."""
    state = np.zeros((len(segment.idents), _STATE_WIDTH), dtype=np.int64)
    units = segment.price_unit, segment.time_unit
    if not _decode_rows(segment.payload, code, *numbers, direction, ends, *levels, state, *units):
        raise SegmentCorrupt("segment payload does not match its header")


def decode_segment(blob: bytes) -> MarketColumns:
    """Verify and decode a whole file, or raise ``SegmentCorrupt``."""
    segment = verify_segment(blob)
    rows = segment.rows
    code, direction = np.empty(rows, dtype=np.uint32), np.empty(rows, dtype=np.int8)
    numbers = [np.empty(rows, dtype=np.int64) for _ in range(5)]
    ends = tuple(np.empty(rows, dtype=np.uint64) for _ in SIDE_FIELDS)
    levels = _four(np.empty(total, dtype=np.int64) for total in segment.level_totals)
    fill_arrays(segment, code, numbers, direction, ends, levels)
    counts = np.stack([np.diff(side, prepend=np.uint64(0)) for side in ends], axis=1).astype(np.uint8)
    return MarketColumns(segment.idents, code, *numbers, direction, counts, levels)
