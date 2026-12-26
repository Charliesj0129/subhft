"""Decode verified WAL segments straight into ClickHouse Native blocks.

The rows sent are the rows ``_loader_batch.format_market_data`` produces for the same
data. Every column size is known from the verified header, so the block is laid out
once and the decoder writes into it: a five-level row is over 200 bytes in this format,
and copying it again costs more than decoding it.

Instrument text is sent as LowCardinality, so each name crosses the wire once. The
server converts it to the column's own type.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

import numpy as np
from numba import njit

from hft_platform.recorder.wal_segment import (
    IDENT_FIELDS,
    SIDE_FIELDS,
    VerifiedSegment,
    expiry_day,
    fill_arrays,
)

_LOW_CARDINALITY_VERSION = 1
_INDEX_IS_UINT16 = 1
_HAS_ADDITIONAL_KEYS = 1 << 9
_NEED_UPDATE_DICTIONARY = 1 << 10
_thread = threading.local()
_NUMBER_FIELDS = ("exch_ts", "ingest_ts", "seq_no", "price_scaled", "volume")


@dataclass(frozen=True, slots=True)
class NativeBlock:
    """One serialized block; its length is the row count, like the row lists it replaces.

    The payload is valid until the same thread builds its next block. The loader inserts
    a block before it reads another file, so it never needs a second one.
    """

    payload: memoryview
    rows: int

    def __len__(self) -> int:
        return self.rows


@njit(cache=True, nogil=True)
def _spread(lookup, code, out):
    for row in range(len(code)):
        out[row] = lookup[code[row]]


@njit(cache=True, nogil=True)
def _not_before(values, floor):
    for row in range(len(values)):
        if values[row] < floor[row]:
            values[row] = floor[row]


def _varint(value: int) -> bytes:
    out = bytearray()
    while value >= 128:
        out.append(value & 127 | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _text(value: str) -> bytes:
    encoded = value.encode("utf-8")
    return _varint(len(encoded)) + encoded


def _reusable_buffer(size: int) -> np.ndarray:
    """Return this thread's block buffer, growing it when needed.

    A full segment needs about 113 MB. Touching new pages for each one cost five times
    more than decoding when memory was scarce, so the thread keeps its buffer.
    """
    held = getattr(_thread, "buffer", None)
    if held is None or len(held) < size:
        held = _thread.buffer = np.empty(size + size // 8, dtype=np.uint8)
    return held[:size]


class _Layout:
    """Column headers and reserved array space, in the order they are sent."""

    def __init__(self) -> None:
        self._parts: list[tuple[int, bytes | tuple[str, str, int]]] = []
        self._size = 0

    def raw(self, content: bytes) -> None:
        self._parts.append((self._size, content))
        self._size += len(content)

    def array(self, name: str, dtype: str, count: int) -> None:
        self._parts.append((self._size, (name, dtype, count)))
        self._size += np.dtype(dtype).itemsize * count

    def allocate(self) -> tuple[np.ndarray, dict[str, np.ndarray]]:
        buffer = _reusable_buffer(self._size)
        arrays = {}
        for offset, part in self._parts:
            if isinstance(part, bytes):
                buffer[offset : offset + len(part)] = np.frombuffer(part, dtype=np.uint8)
            else:
                name, dtype, count = part
                arrays[name] = np.frombuffer(buffer, dtype=dtype, count=count, offset=offset)
        return buffer, arrays


def _ident_column(layout: _Layout, name: str, values: list[Any], rows: int) -> np.ndarray:
    """Lay out one instrument column and return its value for each instrument code."""
    if name == "strike_scaled":
        layout.raw(_text("Int64"))
        layout.array(name, "<i8", rows)
        return np.array(values, dtype=np.int64)
    if name == "expiry":
        layout.raw(_text("Date"))
        layout.array(name, "<u2", rows)
        return np.array([expiry_day(value) for value in values], dtype=np.uint16)
    keys = {value: index for index, value in enumerate(dict.fromkeys(values))}
    kind = _INDEX_IS_UINT16 | _HAS_ADDITIONAL_KEYS | _NEED_UPDATE_DICTIONARY
    layout.raw(_text("LowCardinality(String)"))
    layout.raw(np.array([_LOW_CARDINALITY_VERSION, kind, len(keys)], dtype="<u8").tobytes())
    layout.raw(b"".join(map(_text, keys)))
    layout.raw(np.uint64(rows).tobytes())
    layout.array(name, "<u2", rows)
    return np.array([keys[value] for value in values], dtype=np.uint16)


def market_data_block(segment: VerifiedSegment) -> tuple[list[str], NativeBlock]:
    """Return ``(column names, block)`` for ``hft.market_data``, or raise ``SegmentCorrupt``."""
    rows = segment.rows
    names = [*IDENT_FIELDS, *_NUMBER_FIELDS, "trade_direction", *SIDE_FIELDS]
    layout = _Layout()
    layout.raw(_varint(len(names)) + _varint(rows))
    lookups = {}
    for position, name in enumerate(IDENT_FIELDS):
        layout.raw(_text(name))
        lookups[name] = _ident_column(layout, name, [ident[position] for ident in segment.idents], rows)
    for name in _NUMBER_FIELDS:
        layout.raw(_text(name) + _text("UInt64" if name == "seq_no" else "Int64"))
        layout.array(name, "<i8", rows)
    layout.raw(_text("trade_direction") + _text("Int8"))
    layout.array("trade_direction", "i1", rows)
    for name, total in zip(SIDE_FIELDS, segment.level_totals, strict=True):
        layout.raw(_text(name) + _text("Array(Int64)"))
        layout.array(f"{name}.ends", "<u8", rows)
        layout.array(name, "<i8", total)
    buffer, arrays = layout.allocate()
    code = np.empty(rows, dtype=np.uint32)
    fill_arrays(
        segment,
        code,
        [arrays[name] for name in _NUMBER_FIELDS],
        arrays["trade_direction"],
        tuple(arrays[f"{name}.ends"] for name in SIDE_FIELDS),
        [arrays[name] for name in SIDE_FIELDS],
    )
    _not_before(arrays["ingest_ts"], arrays["exch_ts"])
    for name, lookup in lookups.items():
        _spread(lookup, code, arrays[name])
    return names, NativeBlock(memoryview(buffer), rows)
