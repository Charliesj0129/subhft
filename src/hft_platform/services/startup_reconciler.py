"""Bug #32 structural fix: backfill broker-side fills missed during restart.

When the engine restarts, in-flight Shioaji fill callbacks die with the
process. Any broker fill that arrives during the restart window is silently
lost -- `hft.fills` ends the day with fewer rows than the broker's P&L summary,
and platform position drifts from broker truth.

This service runs once at bootstrap (after broker login, before strategies
start). It asks the broker for its deal records, compares them with what
`hft.fills` and the not-yet-loaded WAL files hold, and inserts any missing rows
tagged `strategy_id='UNKNOWN'` so forensic queries see the full picture.

The source is the broker's own deal records, whose payload has the same keys as
the live deal callback, so a backfilled row carries the same
`(broker_order_id, fill_id)` as the row the callback would have written. The
P&L-detail and position-detail queries used before cannot serve: neither
carries a fill id together with an order number, so every row was dropped and
the pass reported "0 fills" as success.

Failure mode: fail-soft (logged + metered; bootstrap continues so a
temporarily-down broker query cannot strand the engine on restart), but never
silent. A record that cannot be read is an error, not an absent fill.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.infra.ch_client import get_ch_client
from hft_platform.recorder._loader_wal import parse_batch_table_name, parse_table_from_filename

logger = get_logger("services.startup_reconciler")

_CLICKHOUSE_PRICE_SCALE = 1_000_000
_WINDOW_MARGIN_NS = 12 * 3600 * 1_000_000_000
_LIVE_MARGIN_NS = 2_000_000_000


class RecordedFill(NamedTuple):
    """Identity of one fill row the platform already holds."""

    broker_order_id: str
    fill_id: str
    ts_ns: int
    price_scaled: int
    qty: int


class ChFillsQuery(Protocol):
    """`hft.fills` reader/writer surface used by the reconciler."""

    async def fetch_recorded_fills(self, start_ns: int, end_ns: int) -> set[RecordedFill]: ...

    async def insert_fill(self, row: dict[str, Any]) -> None: ...


class ClickHouseFillsQueryClient:
    """Fills already recorded: ClickHouse rows plus WAL files not loaded yet.

    The recorder's default mode writes the WAL first and a separate loader moves
    it into ClickHouse. Right after a restart the newest fills may exist only as
    files; reading ClickHouse alone would insert them a second time, and the two
    rows would never merge because `strategy_id` is part of the sort key.
    """

    __slots__ = ("_client", "_wal_dir")

    def __init__(self, client: Any | None = None, wal_dir: str | None = None) -> None:
        self._client = client
        self._wal_dir = Path(wal_dir if wal_dir is not None else os.getenv("HFT_WAL_DIR", ".wal"))

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = get_ch_client()
        return self._client

    async def fetch_recorded_fills(self, start_ns: int, end_ns: int) -> set[RecordedFill]:
        return await asyncio.to_thread(self._fetch_recorded_fills_sync, start_ns, end_ns)

    def _fetch_recorded_fills_sync(self, start_ns: int, end_ns: int) -> set[RecordedFill]:
        """WAL first, then ClickHouse: a file loaded in between is then seen in the second read."""
        recorded = {fill for fill in self._read_wal_fills() if start_ns <= fill.ts_ns <= end_ns}
        query = (
            "SELECT DISTINCT broker_order_id, fill_id, ts_exchange, price_scaled, qty "
            "FROM hft.fills "
            "WHERE ts_exchange BETWEEN {start_ns:Int64} AND {end_ns:Int64}"
        )
        result = self._get_client().query(query, parameters={"start_ns": start_ns, "end_ns": end_ns})
        for order_id, fill_id, ts_ns, price_scaled, qty in result.result_rows:
            recorded.add(RecordedFill(str(order_id), str(fill_id), int(ts_ns), int(price_scaled), int(qty)))
        return recorded

    def _read_wal_fills(self) -> Iterator[RecordedFill]:
        """Fill rows in top-level WAL files. A fill row that cannot be read raises.

        A file that disappears while being listed was archived by the loader
        after its rows reached ClickHouse.
        """
        if not self._wal_dir.is_dir():
            return
        for path in sorted(self._wal_dir.glob("*.jsonl")):
            file_table = parse_table_from_filename(path.name)
            if file_table != "fills" and not path.name.startswith(("batch_", "emergency_")):
                continue
            try:
                with path.open("rb") as handle:
                    yield from _wal_file_fills(handle, file_table)
            except FileNotFoundError:
                continue

    async def insert_fill(self, row: dict[str, Any]) -> None:
        await asyncio.to_thread(self._insert_fill_sync, row)

    def _insert_fill_sync(self, row: dict[str, Any]) -> None:
        columns = list(row.keys())
        values = [[row[column] for column in columns]]
        self._get_client().insert("hft.fills", values, column_names=columns)


def _wal_file_fills(lines: Any, table: str) -> Iterator[RecordedFill]:
    """Fill rows of one WAL file; a section header switches the current table."""
    for line in lines:
        if b'"__wal_table__"' in line:
            table = parse_batch_table_name(str(json.loads(line)["__wal_table__"]))
        elif table == "fills" and line.strip():
            row = json.loads(line)
            yield RecordedFill(
                str(row["broker_order_id"]),
                str(row["fill_id"]),
                int(row["ts_exchange"]),
                int(row["price_scaled"]),
                int(row["qty"]),
            )


@dataclass(slots=True)
class _NormalizedFill:
    broker_order_id: str
    fill_id: str
    symbol: str
    side: str
    qty: int
    price_scaled: int
    ts_ns: int

    def recorded(self) -> RecordedFill:
        return RecordedFill(self.broker_order_id, self.fill_id, self.ts_ns, self.price_scaled, self.qty)


@dataclass(slots=True)
class ReconcileResult:
    """``broker_query_error`` means the comparison did not happen at all."""

    broker_fills: int = 0
    platform_fills: int = 0
    inserted: int = 0
    unreadable: int = 0
    left_to_live: int = 0
    broker_query_error: bool = False
    elapsed_seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


def _required_text(record: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise ValueError(f"missing {'/'.join(keys)}")


def _finite_number(record: dict[str, Any], key: str) -> float:
    value = record.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"bad {key}")
    return float(value)


def _parse_record(record: Any) -> _NormalizedFill:
    """One broker deal record as a fill. Raises ``ValueError`` naming the field it cannot read.

    Field choice follows ``ExecutionNormalizer.normalize_fill``: ``ordno`` is the
    order number, ``seqno`` the fill id, ``full_code`` wins over ``code``, and
    ``ts`` is in seconds.
    """
    if not isinstance(record, dict):
        raise ValueError(f"record is {type(record).__name__}, not a mapping")
    action = record.get("action")
    side = str(getattr(action, "value", action)).strip().upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("bad action")
    qty = _finite_number(record, "quantity")
    if qty <= 0 or qty != int(qty):
        raise ValueError("bad quantity")
    ts = _finite_number(record, "ts")
    if not 1e9 <= ts < 1e10:
        raise ValueError("bad ts")
    return _NormalizedFill(
        broker_order_id=_required_text(record, "ordno"),
        fill_id=_required_text(record, "seqno"),
        symbol=_required_text(record, "full_code", "code"),
        side=side,
        qty=int(qty),
        price_scaled=int(round(_finite_number(record, "price") * _CLICKHOUSE_PRICE_SCALE)),
        ts_ns=int(ts * 1_000_000_000),
    )


def _missing_fills(fills: list[_NormalizedFill], recorded: set[RecordedFill]) -> list[_NormalizedFill]:
    """Broker fills with no recorded row of their own.

    ``fill_id`` is the order's sequence number, so partial fills of one order
    share it; matching on the key alone would hide the second part. Exact rows
    are paired first, then rows that differ only in time.
    """
    unmatched = [fill for fill in fills if fill.recorded() not in recorded]
    exact = {fill.recorded() for fill in fills}
    spare = Counter(row._replace(ts_ns=0) for row in recorded if row not in exact)
    missing: list[_NormalizedFill] = []
    for fill in unmatched:
        key = fill.recorded()._replace(ts_ns=0)
        if spare[key] > 0:
            spare[key] -= 1
        else:
            missing.append(fill)
    return missing


class StartupReconciler:
    """Backfill broker-side fills missed during engine restart."""

    __slots__ = ("_broker", "_ch", "_metrics")

    def __init__(self, broker_fill_source: Any, ch_fills_query: ChFillsQuery, metrics: Any) -> None:
        self._broker = broker_fill_source
        self._ch = ch_fills_query
        self._metrics = metrics

    async def run(self, live_since_ns: int | None = None, live_deals: Sequence[Any] = ()) -> ReconcileResult:
        """One pass. Fills the live callbacks deliver are not inserted.

        ``live_since_ns`` is when the callbacks were registered. The exchange clock
        and ours differ, so a fill within a small margin of it may belong to either
        side. It is left to the callbacks only if ``live_deals``, the payloads they
        have delivered so far, holds it.
        """
        start = time.perf_counter()
        result = ReconcileResult()
        await self._reconcile(result, live_since_ns, live_deals)
        result.elapsed_seconds = time.perf_counter() - start
        self._metrics.startup_reconciler_run_seconds.observe(result.elapsed_seconds)
        log = logger.error if result.errors else logger.info
        log(
            "startup_reconciler.incomplete" if result.errors else "startup_reconciler.complete",
            broker_fills=result.broker_fills,
            platform_fills=result.platform_fills,
            inserted=result.inserted,
            unreadable=result.unreadable,
            left_to_live=result.left_to_live,
            errors=result.errors[:5],
            elapsed_seconds=round(result.elapsed_seconds, 3),
        )
        return result

    def _fail(self, result: ReconcileResult, message: str) -> None:
        result.errors.append(message)
        self._metrics.startup_reconciler_missing_fills_total.labels(result="error").inc()

    async def _not_live(
        self, fills: list[_NormalizedFill], live_since_ns: int, live_deals: Sequence[Any], result: ReconcileResult
    ) -> list[_NormalizedFill]:
        """The fills no live callback will record.

        Waits out the margin first, so a callback still in flight is not mistaken
        for one that never came. If a delivered payload cannot be read, the fills
        near the boundary stay with the callbacks: a duplicate row never merges.
        """
        first_ns, last_ns = live_since_ns - _LIVE_MARGIN_NS, live_since_ns + _LIVE_MARGIN_NS
        settled = [fill for fill in fills if fill.ts_ns < first_ns]
        boundary = [fill for fill in fills if first_ns <= fill.ts_ns <= last_ns]
        if not boundary:
            return settled
        await asyncio.sleep(max(0, last_ns + _LIVE_MARGIN_NS - timebase.now_ns()) / 1_000_000_000)
        try:
            delivered = {_parse_record(deal).recorded() for deal in tuple(live_deals)}
        except ValueError as exc:
            self._fail(result, f"live_deal_unreadable: {exc}")
            return settled
        return settled + _missing_fills(boundary, delivered)

    async def _reconcile(self, result: ReconcileResult, live_since_ns: int | None, live_deals: Sequence[Any]) -> None:
        """Compare and insert.

        Recorded rows are read from 12 h before the first broker fill to 12 h
        after the last: wide enough to absorb a time-zone slip between the two
        records, narrow enough to keep the previous day's same-numbered order out.
        """
        list_fill_records = getattr(self._broker, "list_fill_records", None)
        if not callable(list_fill_records):
            result.broker_query_error = True
            self._fail(result, "unsupported: this broker client cannot list fill records")
            return
        try:
            records = await asyncio.to_thread(list_fill_records)
            if not isinstance(records, list):
                raise TypeError(f"fill records are {type(records).__name__}, not a list")
        except Exception as exc:  # noqa: BLE001
            logger.error("startup_reconciler.broker_query_failed", error_type=type(exc).__name__, error=str(exc))
            result.broker_query_error = True
            self._fail(result, f"broker:{type(exc).__name__}: {exc}")
            return

        result.broker_fills = len(records)
        fills = self._parse_records(records, result)
        if live_since_ns is not None:
            not_live = await self._not_live(fills, live_since_ns, live_deals, result)
            result.left_to_live = len(fills) - len(not_live)
            fills = not_live
        if not fills:
            return

        times = [fill.ts_ns for fill in fills]
        try:
            recorded = await self._ch.fetch_recorded_fills(
                min(times) - _WINDOW_MARGIN_NS, max(times) + _WINDOW_MARGIN_NS
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("startup_reconciler.recorded_fills_failed", error_type=type(exc).__name__, error=str(exc))
            result.broker_query_error = True
            self._fail(result, f"recorded_fills:{type(exc).__name__}: {exc}")
            return

        result.platform_fills = len(recorded)
        for fill in _missing_fills(fills, recorded):
            try:
                await self._ch.insert_fill(self._fill_to_row(fill))
            except Exception as exc:  # noqa: BLE001
                logger.error("startup_reconciler.insert_failed", error_type=type(exc).__name__, error=str(exc))
                self._fail(result, f"insert:{fill.broker_order_id}/{fill.fill_id}:{type(exc).__name__}: {exc}")
                continue
            result.inserted += 1
            self._metrics.startup_reconciler_missing_fills_total.labels(result="inserted").inc()

    def _parse_records(self, records: list[Any], result: ReconcileResult) -> list[_NormalizedFill]:
        """Readable fills, each deal once; ``exchange_seq`` tells equal-looking partial fills apart."""
        seen: set[tuple[RecordedFill, str]] = set()
        fills: list[_NormalizedFill] = []
        for record in records:
            try:
                fill = _parse_record(record)
            except ValueError as exc:
                result.unreadable += 1
                self._fail(result, f"unreadable: {exc}")
                continue
            identity = (fill.recorded(), str(record.get("exchange_seq") or ""))
            if identity not in seen:
                seen.add(identity)
                fills.append(fill)
        return fills

    def _fill_to_row(self, fill: _NormalizedFill) -> dict[str, Any]:
        """Map normalized broker fill → hft.fills row dict."""
        return {
            "ts_exchange": fill.ts_ns,
            "ts_local": fill.ts_ns,
            "client_order_id": "",
            "broker_order_id": fill.broker_order_id,
            "fill_id": fill.fill_id,
            "strategy_id": "UNKNOWN",
            "symbol": fill.symbol,
            "side": fill.side,
            "qty": fill.qty,
            "price_scaled": fill.price_scaled,
            "fee_scaled": 0,
            "tax_scaled": 0,
            "decision_price": 0,
            "arrival_price": 0,
            "instrument_type": "",
            "oc_type": "",
            "source": "startup_reconciler",
        }
