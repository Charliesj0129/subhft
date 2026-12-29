"""scripts/daily_reconcile.py: a query that failed is not an account without positions."""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_connect.driver.transform import NativeTransform

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import daily_reconcile  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path
from check_migrations import MIGRATIONS, replay  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path

DAY = dt.date(2026, 12, 24)


class _ClickHouse:
    """Answers every query with no rows, except for the table that is down."""

    def __init__(self, down: str = "") -> None:
        self.down = down
        self.queries: list[str] = []
        self.statuses: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        self.queries.append(sql)
        if self.down and self.down in sql:
            raise RuntimeError("query failed")
        return SimpleNamespace(result_rows=[])

    def insert(self, table: str, data: list[list[Any]], column_names: list[str]) -> None:
        """Encode the rows as the real client does, with the column types of the migrations."""
        if self.down == table:
            raise RuntimeError("insert failed")
        columns = replay(ROOT / MIGRATIONS)[0].tables[table].columns
        types = [get_from_name(columns[name]) for name in column_names]
        context = InsertContext(table, column_names, types, data)
        for _ in NativeTransform.build_insert(context):
            pass
        if context.insert_exception:
            raise context.insert_exception
        self.statuses += [row[column_names.index("status")] for row in data]


def _run(
    monkeypatch: pytest.MonkeyPatch, clickhouse: _ClickHouse, positions: list[Any] | None, telegram: bool = False
) -> int:
    gateway = SimpleNamespace(get_positions=lambda: positions)
    broker = SimpleNamespace(login=lambda: True, logout=lambda: None, account_gateway=gateway)
    monkeypatch.setattr(
        "hft_platform.feed_adapter.broker_registry.get_broker_factory", lambda name=None: lambda: broker
    )
    monkeypatch.setattr(daily_reconcile, "_get_ch_client", lambda: clickhouse)
    for name in ("HFT_TELEGRAM_BOT_TOKEN", "HFT_TELEGRAM_CHAT_ID"):
        if telegram:
            monkeypatch.setenv(name, "1")
        else:
            monkeypatch.delenv(name, raising=False)
    return asyncio.run(daily_reconcile.run_reconciliation(DAY, dry_run=False))


def test_a_failed_query_is_an_error_and_a_flat_account_is_a_match(monkeypatch: pytest.MonkeyPatch) -> None:
    flat = _ClickHouse()
    assert _run(monkeypatch, flat, positions=[]) == 0
    assert flat.statuses == ["MATCH"]

    for down, positions in (("hft.pnl_snapshots", []), ("hft.orders", []), ("", None)):
        clickhouse = _ClickHouse(down)
        assert _run(monkeypatch, clickhouse, positions) == 2, f"down: {down or 'broker'}"
        assert clickhouse.statuses == []


def _unknown_columns(sql: str) -> set[str]:
    """Lower-case names in the query that are neither a column of its table, an alias nor a function."""
    schema, _, _ = replay(ROOT / MIGRATIONS)
    table = re.search(r"FROM\s+(\w+\.\w+)", sql)
    assert table is not None, sql
    text = re.sub(r"'[^']*'|\{[^}]*\}|%\(\w+\)s", " ", sql).replace(table.group(1), " ")
    aliases = set(re.findall(r"\b(?:AS|as)\s+(\w+)", text))
    names = set(re.findall(r"\b[a-z_][A-Za-z0-9_]*\b(?!\s*\()", text))
    return names - aliases - {"as"} - set(schema.tables[table.group(1)].columns)


def test_queries_name_columns_that_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    clickhouse = _ClickHouse()
    _run(monkeypatch, clickhouse, positions=[])

    assert len(clickhouse.queries) == 2
    assert {name for sql in clickhouse.queries for name in _unknown_columns(sql)} == set()


@pytest.mark.parametrize("matches", [True, False])
def test_a_result_that_cannot_be_stored_is_an_error(monkeypatch: pytest.MonkeyPatch, matches: bool) -> None:
    """A match that is not stored is not announced as OK; a mismatch is still told."""
    sent: list[str] = []

    async def told(self: object, **_: object) -> None:
        sent.append("mismatch")

    async def report(self: object, **_: object) -> None:
        sent.append("OK")

    dispatcher = "hft_platform.notifications.dispatcher.NotificationDispatcher"
    monkeypatch.setattr(f"{dispatcher}.notify_reconciliation_mismatch", told)
    monkeypatch.setattr(f"{dispatcher}.notify_daily_report", report)
    positions = [] if matches else [SimpleNamespace(code="TMFA7", quantity=1, pnl=0)]
    clickhouse = _ClickHouse("hft.reconciliation")

    assert _run(monkeypatch, clickhouse, positions, telegram=True) == 2
    assert sent == ([] if matches else ["mismatch"])
