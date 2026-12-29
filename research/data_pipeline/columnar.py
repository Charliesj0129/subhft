"""Columnar twin of the governed read: the same rows, decisions and hashes, without one Python object per row.

:meth:`research.data_pipeline.reader.GovernedReader.read_window` spends most of a backtest day turning ClickHouse
columns into row tuples and walking them five times. This module applies the same rules to the columns themselves:

* the session rule of :func:`research.data_pipeline.is_session_row`;
* tick dedup ``dedup.RULE_ID`` (:func:`research.data_pipeline.dedup.dedup_tick_rows`);
* the repeated-snapshot rule (:func:`research.data_pipeline.dedup.dedup_bidask_rows`);
* the content digest (:func:`research.data_pipeline.reader.rows_sha256`), byte for byte.

The row functions stay the definition of each rule; ``tests/research/test_columnar_reader.py`` holds the two
implementations equal on generated rows that reach every branch.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numba import njit
from numpy.typing import NDArray

from research.data_pipeline import dedup, quality

BIDASK = "BidAsk"
TICK = "Tick"
_NS_PER_MINUTE = 60_000_000_000
_NS_PER_DAY = 86_400_000_000_000
_TAIPEI_OFFSET_NS = 8 * 3_600 * 1_000_000_000
_EPOCH = dt.date(1970, 1, 1)
_BOOK_COLUMNS = ("bids_price", "asks_price", "bids_vol", "asks_vol")
_HASH_CHUNK_ROWS = 4_096
_INT_CHARS = 20
_ROW_TOKENS = 10
_POWERS = np.array([10**k for k in range(_INT_CHARS)], dtype=np.uint64)
_DIGIT_PAIRS = np.frombuffer("".join(f"{k:02d}" for k in range(100)).encode("ascii"), dtype=np.uint8)

IntArray = NDArray[np.int64]


@dataclass(frozen=True, slots=True)
class Columns:
    """Rows of one read as columns. Row i of a book column is ``values[offsets[i]:offsets[i + 1]]``."""

    kind: NDArray[np.int8]
    kind_names: tuple[str, ...]
    exch_ts: IntArray
    local_ts: IntArray
    price: IntArray
    volume: IntArray
    direction: IntArray
    offsets: tuple[IntArray, IntArray, IntArray, IntArray]
    values: tuple[IntArray, IntArray, IntArray, IntArray]

    def __len__(self) -> int:
        return len(self.exch_ts)

    def kind_code(self, name: str) -> int:
        """Code of a row type, or -1 when no row has it."""
        return self.kind_names.index(name) if name in self.kind_names else -1

    def book_lengths(self, column: int, rows: IntArray) -> IntArray:
        """Number of levels of each of ``rows`` in one book column."""
        offsets = self.offsets[column]
        return offsets[rows + 1] - offsets[rows]


def _int64(values: Any) -> IntArray:
    """A read-only int64 column: Arrow buffers are read-only, and the kernels are compiled for one kind of array."""
    column = np.ascontiguousarray(np.asarray(values), dtype=np.int64).view()
    column.setflags(write=False)
    return column


def columns_from_arrow(table: Any) -> Columns:
    """Columns of an Arrow table holding the reader's ten columns."""
    import pyarrow as pa  # noqa: PLC0415 - research extra, needed only on the columnar path
    import pyarrow.compute as pc  # noqa: PLC0415

    def _one(name: str) -> Any:
        column = table.column(name)
        if column.null_count:
            raise ValueError(f"column {name} holds nulls; the governed reader has no rule for them")
        chunks = column.chunks
        if not chunks:
            return pa.array([], type=column.type)
        return chunks[0] if len(chunks) == 1 else pa.concat_arrays(chunks)

    kinds = _one("type")
    if pa.types.is_binary(kinds.type):
        kinds = pc.cast(kinds, pa.string())
    encoded = pc.dictionary_encode(kinds)
    names = tuple(str(v) for v in encoded.dictionary.to_pylist())
    if len(names) > 127:
        raise ValueError(f"{len(names)} row types in one read")
    offsets, values = [], []
    for name in _BOOK_COLUMNS:
        column = _one(name)
        raw = np.asarray(column.offsets).astype(np.int64)
        offsets.append(_int64(raw - raw[0] if len(raw) else np.zeros(1, dtype=np.int64)))
        flat = column.flatten()
        if flat.null_count:
            raise ValueError(f"column {name} holds null levels")
        values.append(_int64(flat))
    return Columns(
        kind=np.asarray(encoded.indices).astype(np.int8),
        kind_names=names,
        exch_ts=_int64(_one("exch_ts")),
        local_ts=_int64(_one("local_ts")),
        price=_int64(_one("price_scaled")),
        volume=_int64(_one("volume")),
        direction=_int64(_one("trade_direction")),
        offsets=(offsets[0], offsets[1], offsets[2], offsets[3]),
        values=(values[0], values[1], values[2], values[3]),
    )


def columns_from_rows(rows: Sequence[Sequence[Any]]) -> Columns:
    """Columns of the reader's row tuples; for a client that only returns rows."""
    names: list[str] = []
    codes: list[int] = []
    for row in rows:
        name = str(row[0])
        if name not in names:
            names.append(name)
        codes.append(names.index(name))
    offsets, values = [], []
    for index in range(3, 7):
        lengths = [len(row[index] or ()) for row in rows]
        offsets.append(_int64(np.concatenate([np.zeros(1, dtype=np.int64), np.cumsum(lengths, dtype=np.int64)])))
        values.append(_int64([int(v) for row in rows for v in (row[index] or ())]))
    return Columns(
        kind=np.array(codes, dtype=np.int8),
        kind_names=tuple(names),
        exch_ts=_int64([int(row[1]) for row in rows]),
        local_ts=_int64([int(row[2]) for row in rows]),
        price=_int64([int(row[7] or 0) for row in rows]),
        volume=_int64([int(row[8] or 0) for row in rows]),
        direction=_int64([int(row[9] or 0) for row in rows]),
        offsets=(offsets[0], offsets[1], offsets[2], offsets[3]),
        values=(values[0], values[1], values[2], values[3]),
    )


@njit(cache=True, nogil=True)
def _session_kernel(
    ts: IntArray, first_day: int, open_days: NDArray[np.bool_], bounds: IntArray, out: NDArray[np.bool_]
) -> None:
    day_open, day_close, night_open, night_close = bounds
    for i in range(ts.shape[0]):
        local = ts[i] + _TAIPEI_OFFSET_NS
        day = local // _NS_PER_DAY
        minute = (local - day * _NS_PER_DAY) // _NS_PER_MINUTE
        slot = day - first_day
        if day_open <= minute <= day_close or minute >= night_open:
            out[i] = open_days[slot]
        elif minute < night_close:
            out[i] = open_days[slot - 1]
        else:
            out[i] = False


def session_mask(exch_ts: IntArray, sessions: Collection[str] | None) -> NDArray[np.bool_]:
    """Row by row, ``research.data_pipeline.is_session_row(ts, sessions)``."""
    out = np.zeros(len(exch_ts), dtype=np.bool_)
    if not len(exch_ts):
        return out
    first = (int(exch_ts.min()) + _TAIPEI_OFFSET_NS) // _NS_PER_DAY - 1
    last = (int(exch_ts.max()) + _TAIPEI_OFFSET_NS) // _NS_PER_DAY
    days = range(first, last + 1)
    open_days = np.array(
        [sessions is None or (_EPOCH + dt.timedelta(days=d)).isoformat() in sessions for d in days], dtype=np.bool_
    )
    bounds = np.array(
        [
            quality.DAY_SESSION_OPEN_MINUTE,
            quality.DAY_SESSION_CLOSE_MINUTE,
            quality.NIGHT_SESSION_OPEN_MINUTE,
            quality.NIGHT_SESSION_CLOSE_MINUTE,
        ],
        dtype=np.int64,
    )
    _session_kernel(exch_ts, first, open_days, bounds, out)
    return out


_MAX_SCANNED_RUN = 256


@njit(cache=True, nogil=True)
def _label_sorted_keys(ts: IntArray, price: IntArray, volume: IntArray, key_of: IntArray, copies: IntArray) -> int:
    """Number the distinct keys in order of first appearance; -1 when the input needs the sorting path.

    Equal keys share a timestamp, so on ascending timestamps a key's copies lie in one run.
    """
    n = ts.shape[0]
    keys = 0
    start = 0
    while start < n:
        stop = start + 1
        while stop < n and ts[stop] == ts[start]:
            stop += 1
        if stop - start > _MAX_SCANNED_RUN or (stop < n and ts[stop] < ts[start]):
            return -1
        for i in range(start, stop):
            found = -1
            for j in range(start, i):
                if price[j] == price[i] and volume[j] == volume[i]:
                    found = key_of[j]
                    break
            if found < 0:
                found = keys
                copies[found] = 0
                keys += 1
            key_of[i] = found
            copies[found] += 1
        start = stop
    return keys


def _label_any_keys(ts: IntArray, price: IntArray, volume: IntArray) -> tuple[IntArray, IntArray]:
    n = len(ts)
    order = np.lexsort((volume, price, ts))
    changed = np.ones(n, dtype=np.bool_)
    for column in (ts, price, volume):
        ordered = column[order]
        changed[1:] = changed[1:] & (ordered[1:] == ordered[:-1])
    changed[1:] = ~changed[1:]
    sorted_label = np.cumsum(changed) - 1
    first_row = order[np.flatnonzero(changed)]
    rank: IntArray = np.empty(len(first_row), dtype=np.int64)
    rank[np.argsort(first_row, kind="stable")] = np.arange(len(first_row))
    key_of: IntArray = np.empty(n, dtype=np.int64)
    key_of[order] = rank[sorted_label]
    return key_of, np.bincount(key_of, minlength=len(first_row)).astype(np.int64)


@njit(cache=True, nogil=True)
def _level_multiplicity(
    group: IntArray, copies: IntArray, min_keys: int, max_multiplicity: int, out: IntArray
) -> None:
    """Most common copy count of each run of equal ``group`` (ties to the smaller), 0 where the run is too thin."""
    n = group.shape[0]
    tally = np.zeros(64, dtype=np.int64)
    start = 0
    while start < n:
        stop = start
        largest = 0
        while stop < n and group[stop] == group[start]:
            largest = max(largest, copies[stop])
            stop += 1
        value = 0
        if stop - start >= min_keys:
            if largest >= tally.shape[0]:
                tally = np.zeros(largest + 1, dtype=np.int64)
            for i in range(start, stop):
                tally[copies[i]] += 1
            best = 0
            for count in range(1, largest + 1):
                if tally[count] > best:
                    best = tally[count]
                    value = count
                tally[count] = 0
            value = max(1, min(value, max_multiplicity))
        for i in range(start, stop):
            out[i] = value
        start = stop


@njit(cache=True, nogil=True)
def _keep_first(key_of: IntArray, remaining: IntArray, out: NDArray[np.bool_]) -> None:
    for i in range(key_of.shape[0]):
        if remaining[key_of[i]] > 0:
            remaining[key_of[i]] -= 1
            out[i] = True


def _counted_in_order(codes: IntArray) -> list[tuple[int, int]]:
    """``(code, occurrences)`` in order of first appearance, as a dict filled by a loop would hold them."""
    unique, first, counts = np.unique(codes, return_index=True, return_counts=True)
    return [(int(unique[i]), int(counts[i])) for i in np.argsort(first)]


def tick_keep_mask(
    exch_ts: IntArray,
    price: IntArray,
    volume: IntArray,
    *,
    bucket_seconds: int = dedup.BUCKET_SECONDS,
    min_keys: int = dedup.MIN_KEYS,
    max_multiplicity: int = dedup.MAX_MULTIPLICITY,
) -> tuple[NDArray[np.bool_], dedup.DedupStats]:
    """Which ticks ``dedup.dedup_tick_rows`` keeps, and the same statistics. Any row order is accepted."""
    n = len(exch_ts)
    stats = dedup.DedupStats(bucket_seconds=bucket_seconds, rows_in=n)
    keep = np.zeros(n, dtype=np.bool_)
    if not n:
        return keep, stats
    key_of: IntArray = np.empty(n, dtype=np.int64)
    copies: IntArray = np.empty(n, dtype=np.int64)
    n_keys = _label_sorted_keys(exch_ts, price, volume, key_of, copies)
    if n_keys < 0:
        key_of, copies = _label_any_keys(exch_ts, price, volume)
        n_keys = len(copies)
    copies = copies[:n_keys]
    key_ts: IntArray = np.empty(n_keys, dtype=np.int64)
    key_ts[key_of] = exch_ts
    order = None if np.all(key_ts[1:] >= key_ts[:-1]) else np.argsort(key_ts, kind="stable")
    if order is not None:
        key_ts, copies = key_ts[order], copies[order]

    second = 1_000_000_000
    levels = (("bucket", bucket_seconds * second), ("hour", 3600 * second), ("day", 24 * 3600 * second))
    names = [name for name, _ in levels] + ["none"]
    multiplicity = np.zeros(n_keys, dtype=np.int64)
    used = np.full(n_keys, len(levels), dtype=np.int64)
    decided: IntArray = np.empty(n_keys, dtype=np.int64)
    for level, (_, width) in enumerate(levels):
        _level_multiplicity(key_ts // width, copies, min_keys, max_multiplicity, decided)
        fresh = (multiplicity == 0) & (decided > 0)
        multiplicity[fresh] = decided[fresh]
        used[fresh] = level
        if multiplicity.all():
            break
    multiplicity[multiplicity == 0] = 1
    kept = -(-copies // multiplicity)
    if order is not None:
        for column in (multiplicity, used, kept):
            column[order] = column.copy()
    stats.keys = n_keys
    stats.keys_by_level = {names[code]: count for code, count in _counted_in_order(used)}
    stats.multiplicity_keys = dict(_counted_in_order(multiplicity))
    stats.rows_out = int(kept.sum())
    _keep_first(key_of, kept, keep)
    return keep, stats


@njit(cache=True, nogil=True)
def _same_book(
    a: int,
    b: int,
    o0: IntArray, v0: IntArray, o1: IntArray, v1: IntArray, o2: IntArray, v2: IntArray, o3: IntArray, v3: IntArray,
) -> bool:
    for offsets, values in ((o0, v0), (o1, v1), (o2, v2), (o3, v3)):
        start_a, start_b = offsets[a], offsets[b]
        length = offsets[a + 1] - start_a
        if offsets[b + 1] - start_b != length:
            return False
        for k in range(length):
            if values[start_a + k] != values[start_b + k]:
                return False
    return True


@njit(cache=True, nogil=True)
def _snapshot_kernel(
    rows: IntArray,
    ts: IntArray,
    o0: IntArray, v0: IntArray, o1: IntArray, v1: IntArray, o2: IntArray, v2: IntArray, o3: IntArray, v3: IntArray,
    window_ns: int,
    out: NDArray[np.bool_],
) -> None:
    """``kept`` holds the snapshots already kept at the current timestamp, the row rule's ``seen_at_ts`` set."""
    kept: IntArray = np.empty(rows.shape[0], dtype=np.int64)
    n_kept = 0
    seen_ts = -1
    previous = -1
    for i in range(rows.shape[0]):
        row = rows[i]
        if ts[row] != seen_ts:
            seen_ts = ts[row]
            n_kept = 0
        repeated = False
        for j in range(n_kept - 1, -1, -1):
            if _same_book(row, kept[j], o0, v0, o1, v1, o2, v2, o3, v3):
                repeated = True
                break
        if not repeated and previous >= 0 and ts[row] - ts[previous] < window_ns:
            repeated = _same_book(row, previous, o0, v0, o1, v1, o2, v2, o3, v3)
        if repeated:
            continue
        kept[n_kept] = row
        n_kept += 1
        previous = row
        out[i] = True


def snapshot_keep_mask(columns: Columns, rows: IntArray, *, window_ns: int) -> NDArray[np.bool_]:
    """Which of ``rows`` (BidAsk row numbers, in order) ``dedup.dedup_bidask_rows`` keeps."""
    out = np.zeros(len(rows), dtype=np.bool_)
    books = [array for pair in zip(columns.offsets, columns.values, strict=True) for array in pair]
    _snapshot_kernel(rows, columns.exch_ts, *books, window_ns, out)
    return out


_COMMA, _OPEN, _EMPTY, _CLOSE, _ROW_END, _ROW_START = 0, 1, 2, 3, 4, 5


@njit(cache=True, nogil=True)
def _token_kernel(
    rows: IntArray,
    kind: NDArray[np.int8],
    ts: IntArray,
    local_ts: IntArray,
    o0: IntArray, v0: IntArray, o1: IntArray, v1: IntArray, o2: IntArray, v2: IntArray, o3: IntArray, v3: IntArray,
    price: IntArray,
    volume: IntArray,
    direction: IntArray,
    code: NDArray[np.int16],
    number: IntArray,
) -> int:
    """Lay the rows out as JSON tokens: a punctuation code, and the integer that follows it if it has one."""
    n = 0
    for i in range(rows.shape[0]):
        row = rows[i]
        code[n], number[n] = _ROW_START + kind[row], ts[row]
        code[n + 1], number[n + 1] = _COMMA, local_ts[row]
        n += 2
        for offsets, values in ((o0, v0), (o1, v1), (o2, v2), (o3, v3)):
            start, stop = offsets[row], offsets[row + 1]
            if start == stop:
                code[n] = _EMPTY
                n += 1
                continue
            for k in range(start, stop):
                code[n], number[n] = _COMMA, values[k]
                n += 1
            code[n - (stop - start)] = _OPEN
            code[n] = _CLOSE
            n += 1
        code[n], number[n] = _COMMA, price[row]
        code[n + 1], number[n + 1] = _COMMA, volume[row]
        code[n + 2], number[n + 2] = _COMMA, direction[row]
        code[n + 3] = _ROW_END
        n += 4
    return n


@njit(cache=True, nogil=True)
def _json_kernel(
    code: NDArray[np.int16],
    number: IntArray,
    n: int,
    name_offsets: IntArray,
    name_bytes: NDArray[np.uint8],
    buffer: NDArray[np.uint8],
) -> int:
    """Print the tokens. One loop over plain arrays: a call per integer costs more than printing it."""
    comma, opening, closing = np.uint8(44), np.uint8(91), np.uint8(93)
    hundred = np.uint64(100)
    at = 0
    for i in range(n):
        kind = code[i]
        if kind == _COMMA:
            buffer[at] = comma
            at += 1
        elif kind == _OPEN:
            buffer[at], buffer[at + 1] = comma, opening
            at += 2
        elif kind == _CLOSE:
            buffer[at] = closing
            at += 1
            continue
        elif kind == _EMPTY:
            buffer[at], buffer[at + 1], buffer[at + 2] = comma, opening, closing
            at += 3
            continue
        elif kind == _ROW_END:
            buffer[at], buffer[at + 1] = closing, comma
            at += 2
            continue
        else:
            buffer[at] = opening
            at += 1
            for k in range(name_offsets[kind - _ROW_START], name_offsets[kind - _ROW_START + 1]):
                buffer[at] = name_bytes[k]
                at += 1
            buffer[at] = comma
            at += 1
        rest = np.uint64(number[i])
        if number[i] < 0:
            buffer[at] = np.uint8(45)
            at += 1
            rest = np.uint64(0) - rest
        digits = 1
        while digits < _INT_CHARS and rest >= _POWERS[digits]:
            digits += 1
        end = at + digits
        k = end
        while k - at >= 2:
            quotient = rest // hundred
            pair = 2 * np.int64(rest - quotient * hundred)
            k -= 2
            buffer[k], buffer[k + 1] = _DIGIT_PAIRS[pair], _DIGIT_PAIRS[pair + 1]
            rest = quotient
        if k > at:
            buffer[at] = np.uint8(48) + np.uint8(rest)
        at = end
    return at


def columns_sha256(columns: Columns, rows: IntArray) -> str:
    """``reader.rows_sha256`` of the rows numbered ``rows``: sha256 of the same compact JSON bytes."""
    digest = hashlib.sha256()
    names = [json.dumps(name).encode("utf-8") for name in columns.kind_names]
    name_offsets = np.concatenate([np.zeros(1, dtype=np.int64), np.cumsum([len(n) for n in names], dtype=np.int64)])
    name_bytes = np.frombuffer(b"".join(names) or b"\0", dtype=np.uint8)
    longest = max((len(n) for n in names), default=0)
    books = [array for pair in zip(columns.offsets, columns.values, strict=True) for array in pair]
    code: NDArray[np.int16] = np.empty(0, dtype=np.int16)
    number: IntArray = np.empty(0, dtype=np.int64)
    buffer: NDArray[np.uint8] = np.empty(0, dtype=np.uint8)
    for start in range(0, len(rows), _HASH_CHUNK_ROWS):
        chunk = rows[start : start + _HASH_CHUNK_ROWS]
        tokens = len(chunk) * _ROW_TOKENS + sum(int(columns.book_lengths(c, chunk).sum()) for c in range(4))
        if tokens > len(code):
            code, number = np.empty(tokens, dtype=np.int16), np.empty(tokens, dtype=np.int64)
            buffer = np.empty(tokens * (_INT_CHARS + 3) + len(chunk) * longest, dtype=np.uint8)
        n = _token_kernel(
            chunk, columns.kind, columns.exch_ts, columns.local_ts, *books,
            columns.price, columns.volume, columns.direction, code, number,
        )
        used = _json_kernel(code, number, n, name_offsets, name_bytes, buffer)
        digest.update(memoryview(buffer)[:used])
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class ColumnarRead:
    """:class:`research.data_pipeline.reader.WindowRead` with its rows left as columns.

    ``kept`` numbers the rows of ``columns`` that survived every rule, in order.
    """

    symbol: str
    start_ns: int
    end_ns: int
    columns: Columns
    kept: IntArray
    rows_fetched: int
    session_filtered: int
    tick_dedup: dedup.DedupStats
    bidask_removed: int
    depth_counts: dict[int, int] = field(default_factory=dict)
    dedup_context: tuple[int, int] | None = None

    def rows(self) -> Iterator[tuple[Any, ...]]:
        """The kept rows as the row reader's tuples."""
        c = self.columns
        for i in self.kept.tolist():
            books = [c.values[k][c.offsets[k][i] : c.offsets[k][i + 1]].tolist() for k in range(4)]
            yield (
                c.kind_names[c.kind[i]], int(c.exch_ts[i]), int(c.local_ts[i]), *books,
                int(c.price[i]), int(c.volume[i]), int(c.direction[i]),
            )

    def rows_sha256(self) -> str:
        return columns_sha256(self.columns, self.kept)


def govern(
    columns: Columns,
    *,
    symbol: str,
    window: tuple[int, int],
    context: tuple[int, int],
    sessions: Collection[str] | None,
    bidask_window_ns: int,
) -> ColumnarRead:
    """Session rule, dedup over the context days, then the cut to the window, as ``read_window`` orders them."""
    start_ns, end_ns = window
    ts = columns.exch_ts
    inside = (ts >= start_ns) & (ts < end_ns)
    in_session = session_mask(ts, sessions)
    is_tick = columns.kind == columns.kind_code(TICK)
    is_quote = columns.kind == columns.kind_code(BIDASK)

    ticks = np.flatnonzero(in_session & is_tick)
    tick_keep, tick_stats = tick_keep_mask(ts[ticks], columns.price[ticks], columns.volume[ticks])
    quotes = np.flatnonzero(in_session & is_quote)
    quote_keep = snapshot_keep_mask(columns, quotes, window_ns=bidask_window_ns)

    keep = in_session.copy()
    keep[ticks] = tick_keep
    keep[quotes] = quote_keep
    kept = np.flatnonzero(keep & inside)
    kept_quotes = kept[is_quote[kept]]
    depth = np.minimum(columns.book_lengths(0, kept_quotes), columns.book_lengths(1, kept_quotes))
    return ColumnarRead(
        symbol=symbol,
        start_ns=start_ns,
        end_ns=end_ns,
        columns=columns,
        kept=kept,
        rows_fetched=int(inside.sum()),
        session_filtered=int((inside & ~in_session).sum()),
        tick_dedup=tick_stats,
        bidask_removed=int(len(quotes) - quote_keep.sum()),
        depth_counts=dict(_counted_in_order(depth)),
        dedup_context=context,
    )
