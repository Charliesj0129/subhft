"""scripts/weekly_summary.py: a missing number is not a zero."""

from __future__ import annotations

import datetime as dt
import re
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import weekly_summary  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path
from check_migrations import MIGRATIONS, replay  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path

MONDAY = dt.date(2026, 12, 21)
CASH, FEE = 10_000_000, 200_000


class _ClickHouse:
    def __init__(
        self, down: str = "", fills: list[tuple[Any, ...]] | None = None, guardrail: tuple[int, int] = (3, 9)
    ) -> None:
        self.down = down
        self.answers = {"hft.fills": fills or [], "hft.reconciliation": [(0, 0)], "audit.guardrail_log": [guardrail]}
        self.queries: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        self.queries.append(sql)
        self.parameters = parameters
        table = next(name for name in self.answers if name in sql)
        if table == self.down:
            raise RuntimeError("query failed")
        return SimpleNamespace(result_rows=self.answers[table])


def _run(monkeypatch: pytest.MonkeyPatch, clickhouse: _ClickHouse) -> tuple[int, list[str]]:
    """The exit code of the program and what it sent."""
    sent: list[str] = []

    async def send(self: Any, text: str, *, critical: bool = False) -> bool:
        sent.append(text)
        return True

    monkeypatch.setitem(sys.modules, "clickhouse_connect", SimpleNamespace(get_client=lambda **_: clickhouse))
    monkeypatch.setattr("hft_platform.notifications.telegram.TelegramSender.send", send)
    monkeypatch.setattr(sys, "argv", ["weekly_summary.py"])
    try:
        code = weekly_summary.main()
    except SystemExit as exc:
        code = exc.code
    return int(code or 0), sent


def test_a_failed_query_sends_no_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    for down in ("hft.fills", "hft.reconciliation", "audit.guardrail_log"):
        code, sent = _run(monkeypatch, _ClickHouse(down))

        assert sent == [], down
        assert code != 0, down


@pytest.mark.parametrize(
    ("symbol", "net_qty", "bad_sides", "shown"),
    [
        ("TMFA7", 0, 0, "+80 NTD"),
        ("TMFA7", 1, 0, "未知"),
        ("ZZZA7", 0, 0, "未知"),
        ("TMFA7", 0, 1, "未知"),
    ],
)
def test_pnl_is_given_only_when_the_fills_settle_it(
    monkeypatch: pytest.MonkeyPatch, symbol: str, net_qty: int, bad_sides: int, shown: str
) -> None:
    """Sold 10 points above the purchase, 10 NTD a point, 20 NTD of fees."""
    fills = [(MONDAY, symbol, net_qty, CASH, FEE, 2, bad_sides)]

    _, sent = _run(monkeypatch, _ClickHouse(fills=fills))

    assert shown in next(line for line in sent[0].splitlines() if "PnL" in line)


def test_a_week_starts_with_the_friday_night_session() -> None:
    opening = int(dt.datetime.fromisoformat("2026-12-18T15:00:00+08:00").timestamp()) * 10**9
    assert weekly_summary.week_start_ns(MONDAY + dt.timedelta(days=4)) == opening
    assert weekly_summary.trading_day(MONDAY - dt.timedelta(days=2)) == MONDAY


@pytest.mark.parametrize(
    ("friday", "opened", "session_day", "belongs_to"),
    [
        ("2027-01-01", "2026-12-24", "2026-12-25", "2026-12-28"),
        ("2026-10-30", "2026-10-23", "2026-10-24", "2026-10-27"),
        ("2026-04-10", "2026-04-02", "2026-04-03", "2026-04-07"),
    ],
    ids=["holiday on the Friday before", "holiday on the Monday", "both"],
)
def test_a_week_after_a_holiday_keeps_its_opening_night(
    friday: str, opened: str, session_day: str, belongs_to: str
) -> None:
    opening = int(dt.datetime.fromisoformat(f"{opened}T15:00:00+08:00").timestamp()) * 10**9
    assert weekly_summary.week_start_ns(dt.date.fromisoformat(friday)) == opening
    assert weekly_summary.trading_day(dt.date.fromisoformat(session_day)) == dt.date.fromisoformat(belongs_to)


@pytest.mark.parametrize(
    ("friday", "closed", "next_friday"),
    [("2026-12-25", "2026-12-24", "2027-01-01"), ("2026-12-18", "2026-12-18", "2026-12-25")],
    ids=["the Friday is a holiday", "the Friday is a trading day"],
)
def test_a_night_session_is_counted_in_one_week_only(friday: str, closed: str, next_friday: str) -> None:
    closing = int(dt.datetime.fromisoformat(f"{closed}T15:00:00+08:00").timestamp()) * 10**9
    assert weekly_summary.week_end_ns(dt.date.fromisoformat(friday)) == closing
    assert weekly_summary.week_start_ns(dt.date.fromisoformat(next_friday)) == closing


def test_the_client_library_is_one_the_image_installs() -> None:
    """The script asked for clickhouse_driver, which no dependency list names, so it could never read a week."""
    source = (ROOT / "scripts" / "weekly_summary.py").read_text()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    wanted = {
        name.replace("_", "-")
        for name in re.findall(r"import (clickhouse_\w+)|from (clickhouse_\w+)", source)
        for name in name
        if name
    }
    assert wanted
    assert all(any(line.startswith(name) for line in project) for name in wanted)


def test_halts_are_counted_from_the_guardrail_log(monkeypatch: pytest.MonkeyPatch) -> None:
    code, sent = _run(monkeypatch, _ClickHouse())

    assert code == 0
    assert len(sent) == 1
    assert re.search(r"HALT:.*\b3 次", sent[0])


def test_a_week_without_a_fill_claims_no_result(monkeypatch: pytest.MonkeyPatch) -> None:
    code, sent = _run(monkeypatch, _ClickHouse())

    assert code == 0
    lines = [line for line in sent[0].splitlines() if re.search("PnL|成交|最佳日|最差日", line)]
    assert len(lines) == 4
    assert all(line.endswith(": 沒有成交紀錄") for line in lines), lines


@pytest.mark.parametrize(("rows", "shown"), [(0, "HALT: ❓ 沒有紀錄"), (4, "HALT: ✅ 0 次")])
def test_no_halt_is_claimed_only_from_a_log_that_has_rows(
    monkeypatch: pytest.MonkeyPatch, rows: int, shown: str
) -> None:
    code, sent = _run(monkeypatch, _ClickHouse(guardrail=(0, rows)))

    assert code == 0
    assert shown in sent[0].splitlines()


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
    _run(monkeypatch, clickhouse)

    assert clickhouse.queries
    assert {name for sql in clickhouse.queries for name in _unknown_columns(sql)} == set()
