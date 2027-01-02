#!/usr/bin/env python3
"""Weekly reliability summary — sent Friday 14:00 via Telegram.

Usage:
    source .env && python scripts/weekly_summary.py [--dry-run]

Exit 0 when the summary was sent (or gathered, with --dry-run), 1 when a query or the sending failed. A failed
query sends nothing. A number that the recorded data does not settle is shown as unknown, not as zero.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

TAIPEI = timezone(timedelta(hours=8))
NS = 1_000_000_000
FILL_PRICE_SCALE = 1_000_000
FEE_SCALE = 10_000
UNKNOWN = "未知"
NO_FILLS = "沒有成交紀錄"
NO_ROWS = "❓ 沒有紀錄"

FILLS_SQL = """
    SELECT toDate(toDateTime(intDiv(ts_exchange, 1000000000), 'Asia/Taipei') + INTERVAL 9 HOUR) AS session_day,
           symbol,
           sum(if(side = 'BUY', 1, -1) * toInt64(qty)) AS net_qty,
           sum(if(side = 'BUY', -1, 1) * toInt64(price_scaled) * toInt64(qty)) AS cash_scaled,
           sum(fee_scaled) AS fees,
           count() AS fill_count,
           countIf(side NOT IN ('BUY', 'SELL')) AS bad_sides
    FROM hft.fills
    WHERE ts_exchange >= %(start_ns)s AND ts_exchange < %(end_ns)s
    GROUP BY session_day, symbol
"""
RECONCILIATION_SQL = """
    SELECT countIf(status = 'MATCH'), count()
    FROM hft.reconciliation
    WHERE event_date >= %(start)s AND event_date <= %(end)s
"""
HALTS_SQL = """
    SELECT countIf(new_state = 'HALT' AND old_state != 'HALT'), count()
    FROM audit.guardrail_log
    WHERE ts_ns >= %(start_ns)s AND ts_ns < %(end_ns)s
"""


@dataclass(frozen=True)
class Week:
    start: date
    end: date
    fills: int
    pnl_by_day: dict[date, int | None]
    days_matched: int
    days_reconciled: int
    halts: int
    guardrail_rows: int

    def text(self) -> str:
        known = [pnl for pnl in self.pnl_by_day.values() if pnl is not None]
        settled = len(known) == len(self.pnl_by_day)
        numbers = (sum(known), max(known, default=0), min(known, default=0))
        total, best, worst = (f"{n:+,} NTD" if settled else UNKNOWN for n in numbers)
        days = len(self.pnl_by_day)
        traded = f"{days} 天 | 日均成交: {self.fills / max(days, 1):.1f} 次"
        if not self.fills:
            total = best = worst = traded = NO_FILLS
        if not self.days_reconciled:
            matched = NO_ROWS
        elif self.days_matched == self.days_reconciled:
            matched = f"✅ {self.days_reconciled} 次全數吻合"
        else:
            matched = f"❌ {self.days_reconciled} 次中 {self.days_matched} 次吻合"
        halted = f"{'⚠️' if self.halts else '✅'} {self.halts} 次" if self.guardrail_rows else NO_ROWS
        return (
            f"📈 週報 W{self.end.isocalendar()[1]} ({self.start} ~ {self.end})\n"
            f"總 PnL（扣費用）: {total}\n"
            f"有成交: {traded}\n"
            f"最佳日: {best}\n"
            f"最差日: {worst}\n"
            f"對帳: {matched}\n"
            f"HALT: {halted}\n"
            f"重連、延遲、RSS、可用率: {UNKNOWN}"
        )


def trading_day(session_day: date) -> date:
    """A night session belongs to the next trading day: Friday's to Monday, or later when Monday is a holiday."""
    from hft_platform.core.market_calendar import get_calendar

    calendar = get_calendar()
    return session_day if calendar.is_trading_day(session_day) else calendar.next_trading_day(session_day)


def _afternoon_ns(day: date) -> int:
    """15:00 in Taipei, when the night session of the next trading day starts."""
    return int(datetime(day.year, day.month, day.day, 15, tzinfo=TAIPEI).timestamp()) * NS


def week_start_ns(today: date) -> int:
    """15:00 on the last trading day before this week, when the night session that opens the week starts."""
    from hft_platform.core.market_calendar import get_calendar

    return _afternoon_ns(get_calendar().previous_trading_day(today - timedelta(days=today.weekday())))


def week_end_ns(today: date) -> int:
    """15:00 on the last trading day up to today: the night session after it opens the next week, not this one."""
    from hft_platform.core.market_calendar import get_calendar

    calendar = get_calendar()
    return _afternoon_ns(today if calendar.is_trading_day(today) else calendar.previous_trading_day(today))


def _pnl_ntd(symbol: str, net_qty: int, cash_scaled: int, fees: int, bad_sides: int) -> int | None:
    """What the fills of a day earned; None when a position stays open or the point value is unknown."""
    from hft_platform.tca.analyzer import _default_fee_yaml_path, load_point_value_config

    point_values, products = load_point_value_config(_default_fee_yaml_path())
    point_value = point_values.get(products.get(symbol) or products.get(symbol[:3], ""))
    if net_qty or bad_sides or point_value is None:
        return None
    return (cash_scaled * point_value * FEE_SCALE - fees * FILL_PRICE_SCALE) // (FILL_PRICE_SCALE * FEE_SCALE)


def _client() -> Any:
    """The ClickHouse client that the image has, with the settings of ``daily_reconcile.py``."""
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=os.environ.get("HFT_CLICKHOUSE_HOST", "localhost"),
        port=int(os.environ.get("HFT_CLICKHOUSE_PORT", "8123")),
        username=os.environ.get("HFT_CLICKHOUSE_USER", "default"),
        password=os.environ.get("HFT_CLICKHOUSE_PASSWORD", ""),
    )


def gather(today: date) -> Week:
    """The week's data from ClickHouse; any failure is raised."""
    client = _client()
    start = today - timedelta(days=today.weekday())
    window = {"start_ns": week_start_ns(today), "end_ns": week_end_ns(today)}

    fills = 0
    results: dict[date, list[int | None]] = defaultdict(list)
    for session_day, symbol, net_qty, cash_scaled, fees, count, bad_sides in client.query(
        FILLS_SQL, parameters=window
    ).result_rows:
        fills += count
        results[trading_day(session_day)].append(_pnl_ntd(symbol, net_qty, cash_scaled, fees, bad_sides))
    pnl_by_day = {
        day: None if None in found else sum(pnl for pnl in found if pnl is not None) for day, found in results.items()
    }
    matched, reconciled = client.query(
        RECONCILIATION_SQL, parameters={"start": str(start), "end": str(today)}
    ).result_rows[0]
    halts, guardrail_rows = client.query(HALTS_SQL, parameters=window).result_rows[0]
    return Week(start, today, fills, pnl_by_day, matched, reconciled, halts, guardrail_rows)


async def run_summary(dry_run: bool = False) -> int:
    """Gather the week and send it; the exit code."""
    try:
        text = gather(datetime.now(TAIPEI).date()).text()
    except Exception:  # noqa: BLE001
        logger.error("weekly_data_query_failed", exc_info=True)
        return 1
    logger.info("weekly_summary", text=text)
    if dry_run:
        return 0

    from hft_platform.notifications.telegram import TelegramSender

    sender = TelegramSender(enabled=True)
    try:
        sent = await sender.send(text)
    finally:
        await sender.close()
    if not sent:
        logger.error("weekly_summary_not_sent")
    return 0 if sent else 1


def main() -> int:
    """Parse arguments and run the weekly summary."""
    parser = argparse.ArgumentParser(description="Weekly reliability summary")
    parser.add_argument("--dry-run", action="store_true", help="Gather data only, do not send")
    args = parser.parse_args()
    return asyncio.run(run_summary(dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
