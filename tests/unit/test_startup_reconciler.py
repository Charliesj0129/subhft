"""Startup broker-fill backfill (Bug #32), driven by records shaped like the SDK's.

An engine restart loses in-flight callbacks, so fills from the restart window
never reach ``hft.fills``. The reconciler asks the broker for its deal records
and inserts the missing ones as ``strategy_id='UNKNOWN'``.

The previous stubs used invented field names (``id``/``order_id``/ns ``ts``), so
the tests passed while every real row was dropped. The records here carry exactly
the keys ``_core.pyi`` documents for ``FuturesDealEvent``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.services.startup_reconciler import (
    ClickHouseFillsQueryClient,
    RecordedFill,
    StartupReconciler,
)

TS = 1_776_000_000.25
TS_NS = int(TS * 1_000_000_000)


def _deal(**overrides: Any) -> dict[str, Any]:
    record = {
        "event_id": "",
        "trade_id": "a1b2c3d4",
        "seqno": "s0001",
        "ordno": "o0001",
        "exchange_seq": "x0001",
        "broker_id": "F002000",
        "account_id": "ACC",
        "action": "Buy",
        "code": "TMF",
        "full_code": "TMFE6",
        "price": 37500.0,
        "quantity": 1,
        "subaccount": "",
        "security_type": "FUT",
        "delivery_month": "202605",
        "strike_price": 0.0,
        "option_right": "Future",
        "market_type": "Day",
        "combo": False,
        "ts": TS,
    }
    return record | overrides


def _row(ordno: str = "o0001", seqno: str = "s0001", ts_ns: int = TS_NS, qty: int = 1) -> RecordedFill:
    return RecordedFill(ordno, seqno, ts_ns, 37_500_000_000, qty)


def _setup(records: Any, recorded: set[RecordedFill] | None = None) -> tuple[StartupReconciler, AsyncMock, MagicMock]:
    listing = MagicMock(side_effect=records) if isinstance(records, Exception) else MagicMock(return_value=records)
    ch = AsyncMock()
    ch.fetch_recorded_fills = AsyncMock(return_value=recorded or set())
    metrics = MagicMock()
    return StartupReconciler(SimpleNamespace(list_fill_records=listing), ch, metrics), ch, metrics


def _inserted(ch: AsyncMock) -> list[dict[str, Any]]:
    return [call.args[0] for call in ch.insert_fill.await_args_list]


@pytest.mark.asyncio
async def test_a_missing_fill_is_inserted_with_the_keys_the_live_callback_would_have_written() -> None:
    reconciler, ch, _ = _setup([_deal(), _deal(ordno="o0002", seqno="s0002", action="Sell")], {_row()})

    result = await reconciler.run()

    (row,) = _inserted(ch)
    assert (row["broker_order_id"], row["fill_id"], row["symbol"], row["side"]) == ("o0002", "s0002", "TMFE6", "SELL")
    assert (row["qty"], row["price_scaled"], row["ts_exchange"]) == (1, 37_500_000_000, TS_NS)
    assert (row["strategy_id"], row["source"]) == ("UNKNOWN", "startup_reconciler")
    assert (result.broker_fills, result.platform_fills, result.inserted, result.errors) == (2, 1, 1, [])


@pytest.mark.asyncio
async def test_nothing_is_inserted_when_every_fill_is_recorded() -> None:
    reconciler, ch, _ = _setup([_deal()], {_row()})

    result = await reconciler.run()

    assert (result.inserted, result.errors) == (0, [])
    ch.insert_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_same_deal_listed_twice_is_inserted_once() -> None:
    reconciler, ch, _ = _setup([_deal(), _deal()])

    assert (await reconciler.run()).inserted == 1
    assert len(_inserted(ch)) == 1


@pytest.mark.asyncio
async def test_a_second_partial_fill_of_a_recorded_order_is_not_hidden_by_the_shared_seqno() -> None:
    later = _deal(exchange_seq="x0002", ts=TS + 3)
    reconciler, ch, _ = _setup([_deal(), later], {_row()})

    await reconciler.run()

    assert [row["ts_exchange"] for row in _inserted(ch)] == [int((TS + 3) * 1_000_000_000)]


@pytest.mark.asyncio
async def test_a_recorded_fill_whose_time_differs_slightly_is_still_the_same_fill() -> None:
    reconciler, ch, _ = _setup([_deal()], {_row(ts_ns=TS_NS + 1_000)})

    assert (await reconciler.run()).inserted == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"ordno": ""},
        {"seqno": None},
        {"code": "", "full_code": ""},
        {"action": "Hold"},
        {"quantity": 0},
        {"quantity": True},
        {"price": float("nan")},
        {"price": None},
        {"ts": 0},
    ],
)
async def test_an_unreadable_record_is_an_error_and_the_readable_ones_still_go_in(bad: dict[str, Any]) -> None:
    reconciler, ch, metrics = _setup([_deal(**bad), _deal(ordno="o0002", seqno="s0002")])

    result = await reconciler.run()

    assert (result.unreadable, result.inserted, len(result.errors)) == (1, 1, 1)
    assert [row["broker_order_id"] for row in _inserted(ch)] == ["o0002"]
    metrics.startup_reconciler_missing_fills_total.labels.assert_any_call(result="error")


@pytest.mark.asyncio
async def test_position_detail_rows_are_reported_as_unreadable_not_as_zero_fills() -> None:
    reconciler, _, _ = _setup([SimpleNamespace(code="TMFE6", price=37500.0, quantity=1, date="2026-04-20")])

    result = await reconciler.run()

    assert (result.broker_fills, result.unreadable, result.inserted) == (1, 1, 0)
    assert result.errors


@pytest.mark.asyncio
@pytest.mark.parametrize("records", [RuntimeError("broker down"), None])
async def test_a_failed_broker_query_is_fail_soft_and_reported(records: Any) -> None:
    reconciler, ch, metrics = _setup(records)

    result = await reconciler.run()

    assert result.broker_query_error is True
    assert len(result.errors) == 1
    metrics.startup_reconciler_missing_fills_total.labels.assert_called_once_with(result="error")
    ch.insert_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_broker_without_fill_records_is_reported_as_unsupported() -> None:
    reconciler = StartupReconciler(SimpleNamespace(), AsyncMock(), MagicMock())

    result = await reconciler.run()

    assert result.broker_query_error is True
    assert result.errors[0].startswith("unsupported")


@pytest.mark.asyncio
async def test_nothing_is_inserted_when_the_recorded_fills_cannot_be_read() -> None:
    reconciler, ch, _ = _setup([_deal()])
    ch.fetch_recorded_fills.side_effect = RuntimeError("clickhouse down")

    result = await reconciler.run()

    assert (result.broker_query_error, result.inserted, len(result.errors)) == (True, 0, 1)
    ch.insert_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_insert_is_counted_and_the_next_fill_is_still_inserted() -> None:
    reconciler, ch, _ = _setup([_deal(), _deal(ordno="o0002", seqno="s0002")])
    ch.insert_fill.side_effect = [RuntimeError("insert refused"), None]

    result = await reconciler.run()

    assert (result.inserted, len(result.errors)) == (1, 1)


@pytest.mark.asyncio
async def test_fills_after_the_live_callbacks_started_are_left_to_them() -> None:
    reconciler, ch, _ = _setup([_deal(), _deal(ordno="o0002", seqno="s0002", ts=TS + 60)])

    result = await reconciler.run(live_since_ns=TS_NS + 30_000_000_000)

    assert [row["broker_order_id"] for row in _inserted(ch)] == ["o0001"]
    assert (result.left_to_live, result.errors) == (1, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("offset_ns", [-1_000_000_000, 1_000_000_000])
async def test_a_fill_near_the_registration_is_inserted_unless_a_callback_delivered_it(offset_ns: int) -> None:
    missed = _deal(ordno="o0002", seqno="s0002")
    reconciler, ch, _ = _setup([_deal(), missed])

    result = await reconciler.run(live_since_ns=TS_NS + offset_ns, live_deals=[_deal()])

    assert [row["broker_order_id"] for row in _inserted(ch)] == ["o0002"]
    assert (result.left_to_live, result.errors) == (1, [])


@pytest.mark.asyncio
async def test_a_callback_still_in_flight_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    from hft_platform.services import startup_reconciler as module

    delivered: list[Any] = []
    waits: list[float] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)
        delivered.append(_deal())

    monkeypatch.setattr(module.asyncio, "sleep", _sleep)
    monkeypatch.setattr(module.timebase, "now_ns", lambda: TS_NS + 1_000_000_000)
    reconciler, ch, _ = _setup([_deal()])

    result = await reconciler.run(live_since_ns=TS_NS, live_deals=delivered)

    assert waits == [3.0]
    assert (result.inserted, result.left_to_live) == (0, 1)
    ch.insert_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_live_deal_leaves_the_boundary_to_the_callbacks_and_is_an_error() -> None:
    reconciler, ch, _ = _setup([_deal()])

    result = await reconciler.run(live_since_ns=TS_NS, live_deals=[{"ordno": "o0001"}])

    assert (result.inserted, result.left_to_live, len(result.errors)) == (0, 1, 1)
    ch.insert_fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_broker_is_queried_off_the_event_loop() -> None:
    threads: list[int] = []

    def listing() -> list[Any]:
        threads.append(threading.get_ident())
        return []

    await StartupReconciler(SimpleNamespace(list_fill_records=listing), AsyncMock(), MagicMock()).run()

    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


def _wal_row(**overrides: Any) -> str:
    row = {
        "ts_exchange": TS_NS,
        "broker_order_id": "o0001",
        "fill_id": "s0001",
        "strategy_id": "R47_MAKER_TMF",
        "price_scaled": 37_500_000_000,
        "qty": 1,
    }
    return json.dumps(row | overrides) + "\n"


def _query_client(wal_dir: Path, rows: list[tuple[Any, ...]] | None = None) -> tuple[ClickHouseFillsQueryClient, Any]:
    client = MagicMock()
    client.query.return_value = SimpleNamespace(result_rows=rows or [])
    return ClickHouseFillsQueryClient(client, wal_dir=str(wal_dir)), client


def _fetch(query: ClickHouseFillsQueryClient) -> set[RecordedFill]:
    return asyncio.run(query.fetch_recorded_fills(TS_NS - 10, TS_NS + 10))


def test_recorded_fills_join_clickhouse_with_both_wal_file_shapes(tmp_path: Path) -> None:
    (tmp_path / f"fills_{TS_NS}_1.jsonl").write_text(_wal_row(broker_order_id="legacy"))
    (tmp_path / f"batch_{TS_NS}_2.jsonl").write_text(
        '{"__wal_table__":"market_data","__row_count__":1}\n{"symbol":"TMFE6"}\n'
        '{"__wal_table__":"hft.fills","__row_count__":1}\n' + _wal_row(broker_order_id="batched")
    )
    (tmp_path / f"market_data_{TS_NS}_3.jsonl").write_text("not a fill\n")
    query, client = _query_client(tmp_path, [("stored", "s0001", TS_NS, 37_500_000_000, 1)])

    recorded = _fetch(query)

    assert {row.broker_order_id for row in recorded} == {"legacy", "batched", "stored"}
    assert client.query.call_args.kwargs["parameters"] == {"start_ns": TS_NS - 10, "end_ns": TS_NS + 10}


def test_wal_fills_outside_the_window_are_not_counted(tmp_path: Path) -> None:
    (tmp_path / f"fills_{TS_NS}_1.jsonl").write_text(_wal_row(ts_exchange=TS_NS + 11))

    assert _fetch(_query_client(tmp_path)[0]) == set()


def test_a_wal_fill_row_that_cannot_be_read_raises_instead_of_looking_absent(tmp_path: Path) -> None:
    (tmp_path / f"fills_{TS_NS}_1.jsonl").write_text('{"fill_id":"s0001","order_id":"o0001"}\n')

    with pytest.raises(KeyError):
        _fetch(_query_client(tmp_path)[0])


def test_a_missing_wal_directory_leaves_clickhouse_as_the_only_source(tmp_path: Path) -> None:
    query, _ = _query_client(tmp_path / "absent", [("stored", "s0001", TS_NS, 37_500_000_000, 1)])

    assert _fetch(query) == {_row(ordno="stored")}


def test_insert_fill_writes_one_row_to_hft_fills(tmp_path: Path) -> None:
    query, client = _query_client(tmp_path)

    asyncio.run(query.insert_fill({"fill_id": "s0001", "qty": 2}))

    client.insert.assert_called_once_with("hft.fills", [["s0001", 2]], column_names=["fill_id", "qty"])
