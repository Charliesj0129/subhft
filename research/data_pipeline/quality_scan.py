"""One-scan source for the raw-table audit: the numbers of seven queries from one pass over each day.

:func:`research.data_pipeline.quality.run_audit` sends one aggregate query per check, and each of them reads the day
again. Every one of those aggregates can be rebuilt from counts per (symbol, row type, exchange minute, strike):
sums and extremes add up, and a duplicate delivery repeats the symbol, type and exchange time, so distinct counts add
up too. :class:`SingleScanClient` stands between the audit and the ClickHouse client, fetches that table once per
ingest day and answers the audit's queries from it. The audit's evaluators and fetchers are unchanged.

The distinct counts are of 64-bit hashes, as in the audit's own SQL. A hash collision between different minutes,
which the per-day count would merge, is counted apart here.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from research.data_pipeline import quality

_TAIPEI_MINUTES = 8 * 60
_DAY_MINUTES = 24 * 60
_EPOCH = dt.date(1970, 1, 1)
_FUTURES = (*quality.GAP_FAMILIES, "EXF", "FXF")

_SQL_TERMS = {
    "<tolerance_ns>": quality.CAUSALITY_TOLERANCE_NS,
    "<table>": quality.SOURCE_TABLE,
    "<ingest_range>": quality._INGEST_RANGE,
    "<gap_seconds>": quality.GAP_COUNT_SECONDS,
    "<second_of_day>": quality._EXCH_SECOND_OF_DAY_EXPR,
    "<day_open>": quality.DAY_SESSION_OPEN_MINUTE * 60,
    "<day_close>": quality.DAY_SESSION_CLOSE_MINUTE * 60,
    "<night_open>": quality.NIGHT_SESSION_OPEN_MINUTE * 60,
    "<night_close>": quality.NIGHT_SESSION_CLOSE_MINUTE * 60,
    "<futures>": quality._FUTURES_FAMILY_PREDICATE,
    "<min_rows>": quality.GAP_MIN_SERIES_ROWS,
}


def _sql(text: str) -> str:
    """Put the audit's own constants and predicates into a query, so both generations share one definition."""
    for term, value in _SQL_TERMS.items():
        text = text.replace(term, str(value))
    return text


MINUTE_QUERY = _sql(
    """
    SELECT
        symbol, type, strike_scaled,
        if(exch_ts > 0, intDiv(exch_ts, 60000000000), -1) AS minute,
        count() AS rows,
        countIf(exch_ts > ingest_ts + <tolerance_ns>) AS causality,
        max(exch_ts - ingest_ts) AS max_skew,
        countIf(price_scaled <= 0) AS nonpositive,
        countIf(length(bids_price) > 0 AND bids_price[1] < 0) AS negative_bid,
        countIf(
            length(bids_price) > 0 AND length(asks_price) > 0
            AND bids_price[1] > 0 AND asks_price[1] > 0
            AND asks_price[1] < bids_price[1]
        ) AS crossed,
        countIf(length(bids_price) != length(bids_vol) OR length(asks_price) != length(asks_vol)) AS ragged,
        countIf(length(bids_price) = 0 AND length(asks_price) = 0) AS empty,
        countIf(trade_direction != 0) AS directed,
        countIf(ingest_ts = exch_ts) AS clamped,
        arrayUniq(groupArray(cityHash64(ingest_ts, seq_no, exch_ts))) AS row_keys,
        arrayUniq(groupArray(cityHash64(
            exch_ts, price_scaled, volume, bids_price, bids_vol, asks_price, asks_vol, trade_direction
        ))) AS content_keys,
        min(exch_ts) AS first_exch_ts,
        max(exch_ts) AS last_exch_ts
    FROM <table>
    WHERE <ingest_range>
    GROUP BY symbol, type, minute, strike_scaled
"""
)

GAP_BY_SERIES_QUERY = _sql(
    """
    SELECT
        toDate(local_day) AS day, symbol, sess, rows,
        arrayMax(gaps) AS max_gap_s,
        arraySum(arrayFilter(gap -> gap > <gap_seconds>, gaps)) AS lost_s,
        if(max_gap_s = 0, secs[1], secs[indexOf(gaps, max_gap_s) - 1]) AS max_gap_start_s
    FROM (
        SELECT
            symbol,
            intDiv(intDiv(exch_ts, 1000000000) + 28800, 86400) AS local_day,
            multiIf(
                <second_of_day>
                    BETWEEN <day_open> AND <day_close>,
                'day',
                <second_of_day> >= <night_open>,
                'night_pm',
                <second_of_day> < <night_close>,
                'night_am',
                'other'
            ) AS sess,
            count() AS rows,
            arraySort(groupUniqArray(intDiv(exch_ts, 1000000000))) AS secs,
            arrayDifference(secs) AS gaps
        FROM <table>
        WHERE type = 'BidAsk' AND exch_ts > 0 AND length(symbol) = 5
          AND (<futures>)
          AND <ingest_range>
        GROUP BY symbol, local_day, sess
        HAVING sess != 'other' AND rows >= <min_rows>
    )
    ORDER BY day, symbol, sess
"""
)

IntArray = NDArray[np.int64]
Row = tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class DayMinutes:
    """One ingest day of :data:`MINUTE_QUERY`: the text keys as codes into sorted names, the rest as int64."""

    day: str
    symbols: tuple[str, ...]
    symbol: IntArray
    kinds: tuple[str, ...]
    kind: IntArray
    numbers: Mapping[str, IntArray]

    def __getitem__(self, name: str) -> IntArray:
        return self.numbers[name]

    def is_kind(self, name: str) -> NDArray[np.bool_]:
        return self.kind == (self.kinds.index(name) if name in self.kinds else -1)

    def symbols_where(self, test: Callable[[str], bool]) -> NDArray[np.bool_]:
        return np.array([test(s) for s in self.symbols], dtype=np.bool_)[self.symbol]

    @property
    def has_exch_ts(self) -> NDArray[np.bool_]:
        return self["minute"] >= 0

    @property
    def local_minute(self) -> IntArray:
        """Taipei minutes since the epoch; meaningful only where :attr:`has_exch_ts`."""
        return self["minute"] + _TAIPEI_MINUTES


def _codes(values: Sequence[str]) -> tuple[tuple[str, ...], IntArray]:
    names = tuple(sorted(set(values)))
    index = {name: code for code, name in enumerate(names)}
    return names, np.array([index[v] for v in values], dtype=np.int64)


def day_minutes(day: str, table: Any) -> DayMinutes:
    """A day from the query's Arrow table."""
    import pyarrow as pa  # noqa: PLC0415 - research extra, needed only by the one-scan audit

    def _text(name: str) -> tuple[tuple[str, ...], IntArray]:
        column = table.column(name).cast(pa.string()).combine_chunks()
        encoded = column.dictionary_encode()
        encoded = encoded.combine_chunks() if isinstance(encoded, pa.ChunkedArray) else encoded
        names, rank = _codes(encoded.dictionary.to_pylist())
        return names, rank[np.asarray(encoded.indices)]

    symbols, symbol = _text("symbol")
    kinds, kind = _text("type")
    numbers = {
        name: np.asarray(table.column(name)).astype(np.int64)
        for name in table.column_names
        if name not in ("symbol", "type")
    }
    return DayMinutes(day, symbols, symbol, kinds, kind, numbers)


def _sum(values: IntArray, where: NDArray[np.bool_] | None = None) -> int:
    return int(values.sum() if where is None else values[where].sum())


def _grouped_sums(keys: IntArray, *columns: IntArray) -> list[tuple[int, ...]]:
    """``(key, sum of each column)`` in key order, summed as integers."""
    unique, inverse = np.unique(keys, return_inverse=True)
    totals = []
    for column in columns:
        total = np.zeros(len(unique), dtype=np.int64)
        np.add.at(total, inverse, column)
        totals.append(total.tolist())
    return list(zip(unique.tolist(), *totals, strict=True))


def _day_stats(d: DayMinutes) -> list[Row]:
    if not len(d["rows"]):
        return []
    minute = d.local_minute % _DAY_MINUTES
    in_session = d.has_exch_ts & (
        ((minute >= quality.DAY_SESSION_OPEN_MINUTE) & (minute <= quality.DAY_SESSION_CLOSE_MINUTE))
        | (minute >= quality.NIGHT_SESSION_OPEN_MINUTE)
        | (minute < quality.NIGHT_SESSION_CLOSE_MINUTE)
    )
    rows = _sum(d["rows"])
    return [
        (
            d.day,
            rows,
            len(d.symbols),
            _sum(d["causality"]),
            int(d["max_skew"].max()),
            _sum(d["rows"], ~in_session),
            _sum(d["nonpositive"], d.is_kind("Tick")),
            _sum(d["negative_bid"]),
            _sum(d["crossed"]),
            _sum(d["ragged"]),
            _sum(d["empty"], d.is_kind("BidAsk")),
            rows - _sum(d["row_keys"]),
            int(d["first_exch_ts"].min()),
            int(d["last_exch_ts"].max()),
        )
    ]


def _month_fields(d: DayMinutes) -> list[Row]:
    if not len(d["rows"]):
        return []
    kinds = [_sum(d["rows"], d.is_kind(kind)) for kind in ("Tick", "BidAsk", "Snapshot")]
    month = int(d.day[:4]) * 100 + int(d.day[5:7])
    return [(month, _sum(d["rows"]), *kinds, _sum(d["directed"], d.is_kind("Tick")))]


def _content(d: DayMinutes) -> list[Row]:
    out: list[Row] = []
    for kind in ("BidAsk", "Tick"):
        part = d.is_kind(kind) & d.has_exch_ts
        hour = d.local_minute[part] % _DAY_MINUTES // 60
        for key, rows, keys in _grouped_sums(hour, d["rows"][part], d["content_keys"][part]):
            out.append((d.day, kind, key, rows, keys))
    return out


def _clamp(d: DayMinutes) -> list[Row]:
    quotes = d.is_kind("BidAsk")
    options = d.symbols_where(lambda s: s.startswith("TXO"))
    futures = d.symbols_where(lambda s: s.startswith(_FUTURES))
    out: list[Row] = []
    for name, group in (("FUT", futures), ("OTHER", ~options & ~futures), ("TXO", options)):
        part = quotes & group
        if part.any():
            out.append((d.day, name, _sum(d["rows"], part), _sum(d["clamped"], part)))
    return out


def _exchange_dates(d: DayMinutes) -> list[Row]:
    late = d.has_exch_ts & (d.local_minute % _DAY_MINUTES >= quality.NON_TRADING_DAY_NIGHT_END_MINUTE)
    dates = d.local_minute[late] // _DAY_MINUTES
    return [((_EPOCH + dt.timedelta(days=day)).isoformat(), rows) for day, rows in _grouped_sums(dates, d["rows"][late])]


def _chain(d: DayMinutes) -> list[Row]:
    listed = np.array([_strike_in_symbol(s) for s in d.symbols], dtype=np.int64)[d.symbol]
    strike = np.where(d["strike_scaled"] > 0, d["strike_scaled"] // 10_000, listed)
    part = d.is_kind("BidAsk") & d.symbols_where(lambda s: s.startswith("TXO") and len(s) == 10) & (strike > 0)
    codes, code_of = _codes([s[8:10] for s in d.symbols])
    code = code_of[d.symbol][part]
    strike, rows = strike[part], d["rows"][part]
    out: list[Row] = []
    for value in np.unique(code).tolist():
        mine = code == value
        strikes = np.unique(strike[mine])
        out.append((d.day, codes[value], int(strikes[0]), int(strikes[-1]), len(strikes), _sum(rows, mine)))
    return out


def _strike_in_symbol(symbol: str) -> int:
    digits = symbol[3:8]
    return int(digits) if digits.isascii() and digits.isdigit() else 0


_FROM_MINUTES: dict[str, Callable[[DayMinutes], list[Row]]] = {
    quality.DAY_STATS_QUERY: _day_stats,
    quality.MONTH_FIELD_QUERY: _month_fields,
    quality.CONTENT_DUP_QUERY: _content,
    quality.CLAMP_QUERY: _clamp,
    quality.EXCH_DATE_QUERY: _exchange_dates,
    quality.CHAIN_QUERY: _chain,
}


@dataclass(frozen=True, slots=True)
class _Answer:
    result_rows: list[Row]


class SingleScanClient:
    """A ClickHouse client for :func:`quality.run_audit` that reads each ingest day once.

    ``max_threads`` and ``max_memory_usage`` replace the audit's own limits when given; the audit's defaults are
    set for a host that is also trading. A day whose scan exceeds the memory limit is answered by the audit's
    original queries, never by an approximation.
    """

    def __init__(self, client: Any, *, max_threads: int | None = None, max_memory_usage: int | None = None) -> None:
        self._client = client
        given = {"max_threads": max_threads, "max_memory_usage": max_memory_usage}
        self._limits = {name: value for name, value in given.items() if value is not None}
        self._days: dict[str, DayMinutes | None] = {}

    def query(self, sql: str, parameters: Mapping[str, Any] | None = None, settings: Any = None) -> Any:
        limits = {**(settings or {}), **self._limits}
        if sql == quality.GAP_QUERY:
            return self._client.query(GAP_BY_SERIES_QUERY, parameters=parameters, settings=limits)
        fold = _FROM_MINUTES.get(sql)
        if fold is None or parameters is None:
            return self._client.query(sql, parameters=parameters, settings=limits)
        rows: list[Row] = []
        for day in _days_between(parameters):
            minutes = self._minutes(day, limits)
            if minutes is None:
                asked = quality._range_parameters(day, day)
                rows.extend(self._client.query(sql, parameters=asked, settings=limits).result_rows)
            else:
                rows.extend(fold(minutes))
        return _Answer(rows)

    def _minutes(self, day: str, limits: Mapping[str, Any]) -> DayMinutes | None:
        if day not in self._days:
            try:
                table = self._client.query_arrow(
                    MINUTE_QUERY, parameters=quality._range_parameters(day, day), settings=dict(limits)
                )
            except Exception as exc:  # noqa: BLE001 - narrowed immediately; re-raised when unrelated
                if not quality._is_memory_limit_error(exc):
                    raise
                self._days[day] = None
            else:
                self._days[day] = day_minutes(day, table)
        return self._days[day]


def _days_between(parameters: Mapping[str, Any]) -> list[str]:
    day, end = (dt.date.fromisoformat(str(parameters[k])[:10]) for k in ("date_from", "date_to_next"))
    return [(day + dt.timedelta(days=i)).isoformat() for i in range((end - day).days)]
