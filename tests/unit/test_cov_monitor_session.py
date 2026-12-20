"""Trading-session helpers of the signal monitor: labels, session start, next-open countdown."""

from __future__ import annotations

import datetime as dt
import importlib.util
import zoneinfo
from pathlib import Path

import pytest

from hft_platform.monitor import _session

TZ = _session._TZ_TAIPEI
FRIDAY = dt.date(2026, 12, 18)
SATURDAY = dt.date(2026, 12, 19)
MONDAY = dt.date(2026, 12, 21)


def at(day: dt.date, hour: int, minute: int, second: int = 0, microsecond: int = 0) -> dt.datetime:
    return dt.datetime(day.year, day.month, day.day, hour, minute, second, microsecond, tzinfo=TZ)


class FakeCalendar:
    """Calendar stand-in recording every question the session helpers ask."""

    def __init__(
        self,
        trading_hours: bool = True,
        trading_day: bool = True,
        next_day: dt.date | None = MONDAY,
    ) -> None:
        self.trading_hours = trading_hours
        self.trading_day = trading_day
        self.next_day = next_day
        self.hours_calls: list[tuple[dt.datetime, str]] = []
        self.day_calls: list[dt.date] = []
        self.next_calls: list[dt.date] = []

    def is_trading_hours(self, ts: dt.datetime, product_type: str | None = None) -> bool:
        self.hours_calls.append((ts, product_type))
        return self.trading_hours

    def is_trading_day(self, date: dt.date) -> bool:
        self.day_calls.append(date)
        return self.trading_day

    def next_trading_day(self, date: dt.date) -> dt.date | None:
        self.next_calls.append(date)
        return self.next_day


@pytest.fixture
def install_calendar(monkeypatch):
    def _install(**kwargs) -> FakeCalendar:
        cal = FakeCalendar(**kwargs)
        monkeypatch.setattr(_session, "get_calendar", lambda: cal)
        return cal

    return _install


def test_timezone_falls_back_to_fixed_utc_plus_8_when_zoneinfo_is_unusable(monkeypatch):
    """A broken zoneinfo import must leave a usable UTC+8 timezone and a debug record."""
    records: list[tuple[str, dict]] = []

    class RecordingLogger:
        def debug(self, event: str, **kwargs) -> None:
            records.append((event, kwargs))

    def broken_zone(name: str):
        raise zoneinfo.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(zoneinfo, "ZoneInfo", broken_zone)
    monkeypatch.setattr("structlog.get_logger", lambda *a, **k: RecordingLogger())
    spec = importlib.util.spec_from_file_location("hft_platform_monitor_session_fallback", Path(_session.__file__))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._TZ_TAIPEI == dt.timezone(dt.timedelta(hours=8))
    assert len(records) == 1
    event, fields = records[0]
    assert event == "operation_fallback"
    assert "Asia/Taipei" in fields["error"]


def test_module_timezone_is_asia_taipei():
    assert isinstance(TZ, zoneinfo.ZoneInfo)
    assert TZ.key == "Asia/Taipei"
    assert dt.datetime(2026, 12, 18, 12, 0, tzinfo=TZ).utcoffset() == dt.timedelta(hours=8)


@pytest.mark.parametrize(
    ("product", "is_trading", "hour", "minute", "expected"),
    [
        ("future", True, 15, 0, (True, "", "Night Session")),
        ("future", True, 23, 59, (True, "", "Night Session")),
        ("option", True, 4, 59, (True, "", "Night Session")),
        ("option", True, 0, 0, (True, "", "Night Session")),
        ("future", True, 5, 0, (True, "", "Day Session")),
        ("future", True, 9, 30, (True, "", "Day Session")),
        ("option", True, 14, 59, (True, "", "Day Session")),
        ("stock", True, 10, 0, (True, "", "Day Session")),
        ("stock", True, 20, 0, (True, "", "Day Session")),
        ("future", False, 8, 30, (False, "[PRE]", "Pre-market")),
        ("option", False, 8, 44, (False, "[PRE]", "Pre-market")),
        ("future", False, 8, 29, (False, "[CLOSED]", "Closed")),
        ("future", False, 8, 45, (False, "[CLOSED]", "Closed")),
        ("option", False, 20, 0, (False, "[CLOSED]", "Closed")),
        ("stock", False, 8, 30, (False, "[PRE]", "Pre-market")),
        ("stock", False, 8, 59, (False, "[PRE]", "Pre-market")),
        ("stock", False, 8, 29, (False, "[CLOSED]", "Closed")),
        ("stock", False, 9, 0, (False, "[CLOSED]", "Closed")),
        ("etf", False, 8, 45, (False, "[CLOSED]", "Closed")),
    ],
)
def test_get_session_info_labels(install_calendar, product, is_trading, hour, minute, expected):
    cal = install_calendar(trading_hours=is_trading)
    now = at(FRIDAY, hour, minute, 30)

    assert _session.get_session_info(product, now) == expected
    assert cal.hours_calls == [(now, product)]


def test_get_session_info_defaults_to_current_taipei_time(install_calendar):
    cal = install_calendar(trading_hours=False)
    before = dt.datetime.now(TZ)

    result = _session.get_session_info("stock")

    after = dt.datetime.now(TZ)
    ((asked, product),) = cal.hours_calls
    assert product == "stock"
    assert asked.tzinfo is TZ
    assert before <= asked <= after
    assert result[0] is False


@pytest.mark.parametrize(
    ("product", "hour", "minute", "expected_day", "expected_hm"),
    [
        ("stock", 10, 30, FRIDAY, (9, 0)),
        ("future", 10, 0, FRIDAY, (8, 45)),
        ("option", 5, 0, FRIDAY, (8, 45)),
        ("future", 15, 0, FRIDAY, (15, 0)),
        ("option", 20, 15, FRIDAY, (15, 0)),
        ("future", 2, 10, FRIDAY - dt.timedelta(days=1), (15, 0)),
        ("option", 4, 59, FRIDAY - dt.timedelta(days=1), (15, 0)),
    ],
)
def test_get_session_start_per_product_and_window(install_calendar, product, hour, minute, expected_day, expected_hm):
    install_calendar(trading_hours=True)
    now = at(FRIDAY, hour, minute, 37, 123456)

    start = _session.get_session_start(product, now)

    assert start == at(expected_day, expected_hm[0], expected_hm[1])
    assert start.second == 0
    assert start.microsecond == 0


def test_get_session_start_is_none_outside_trading_hours(install_calendar):
    cal = install_calendar(trading_hours=False)
    now = at(FRIDAY, 16, 0)

    assert _session.get_session_start("future", now) is None
    assert cal.hours_calls == [(now, "future")]


def test_get_session_start_defaults_to_current_taipei_time(install_calendar):
    cal = install_calendar(trading_hours=False)
    before = dt.datetime.now(TZ)

    assert _session.get_session_start("option") is None

    after = dt.datetime.now(TZ)
    ((asked, product),) = cal.hours_calls
    assert product == "option"
    assert asked.tzinfo is TZ
    assert before <= asked <= after


@pytest.mark.parametrize(
    ("product", "day", "trading_day", "hour", "minute", "next_day", "expected"),
    [
        ("future", FRIDAY, True, 7, 15, MONDAY, "Next: Day 08:45 TST (in 1h30m)"),
        ("option", FRIDAY, True, 8, 0, MONDAY, "Next: Day 08:45 TST (in 45m)"),
        ("future", FRIDAY, True, 10, 0, MONDAY, "Next: Night 15:00 TST (in 5h00m)"),
        ("option", FRIDAY, True, 14, 59, MONDAY, "Next: Night 15:00 TST (in 1m)"),
        ("future", FRIDAY, True, 16, 0, MONDAY, "Next: Mon 08:45 TST (in 64h45m)"),
        ("option", SATURDAY, False, 10, 0, MONDAY, "Next: Mon 08:45 TST (in 46h45m)"),
        ("future", SATURDAY, False, 3, 0, MONDAY, "Next: Mon 08:45 TST (in 53h45m)"),
        ("stock", FRIDAY, True, 8, 0, MONDAY, "Next: Day 09:00 TST (in 1h00m)"),
        ("stock", FRIDAY, True, 8, 30, MONDAY, "Next: Day 09:00 TST (in 30m)"),
        ("stock", FRIDAY, True, 10, 0, MONDAY, "Next: Mon 09:00 TST (in 71h00m)"),
        ("stock", SATURDAY, False, 10, 0, MONDAY, "Next: Mon 09:00 TST (in 47h00m)"),
        ("stock", SATURDAY, False, 7, 0, MONDAY, "Next: Mon 09:00 TST (in 50h00m)"),
        ("future", FRIDAY, True, 16, 0, None, "Next: unknown"),
        ("stock", SATURDAY, False, 10, 0, None, "Next: unknown"),
    ],
)
def test_format_next_open_countdowns(install_calendar, product, day, trading_day, hour, minute, next_day, expected):
    cal = install_calendar(trading_day=trading_day, next_day=next_day)
    now = at(day, hour, minute)

    assert _session.format_next_open(product, now) == expected
    assert cal.day_calls and all(d == day for d in cal.day_calls)


def test_format_next_open_asks_for_the_day_after_now(install_calendar):
    cal = install_calendar(trading_day=False, next_day=MONDAY)

    _session.format_next_open("future", at(SATURDAY, 10, 0))

    assert cal.next_calls == [SATURDAY]


def test_format_next_open_defaults_to_current_taipei_date(install_calendar):
    cal = install_calendar(trading_day=False, next_day=None)
    before = dt.datetime.now(TZ).date()

    assert _session.format_next_open("stock") == "Next: unknown"

    after = dt.datetime.now(TZ).date()
    assert cal.day_calls
    assert before <= cal.day_calls[0] <= after
    assert cal.next_calls == cal.day_calls


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-1, "now"),
        (-3600, "now"),
        (0, "0m"),
        (59, "0m"),
        (60, "1m"),
        (3599, "59m"),
        (3600, "1h00m"),
        (3661, "1h01m"),
        (100 * 3600, "100h00m"),
    ],
)
def test_format_timedelta(seconds, expected):
    assert _session._format_timedelta(dt.timedelta(seconds=seconds)) == expected


def test_format_countdown_embeds_session_open_time_and_delta():
    open_time = at(FRIDAY, 15, 0)

    text = _session._format_countdown("Night", open_time, dt.timedelta(hours=2, minutes=5))

    assert text == "Next: Night 15:00 TST (in 2h05m)"
