"""scripts/monitor_runtime_health.py: a safety state that is missing is not a normal one."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import monitor_runtime_health as monitor

TAIPEI = dt.timezone(dt.timedelta(hours=8))


def _said(monkeypatch: pytest.MonkeyPatch, *rounds: str) -> list[str]:
    """The alert types and other messages over the rounds, with a ClickHouse that has nothing to complain about."""
    found: list[str] = []

    def say(text: str, **fields: Any) -> None:
        found.append(fields.get("type", text))

    log = SimpleNamespace(warning=say, info=say)
    client = SimpleNamespace(query=lambda *_, **__: SimpleNamespace(result_rows=[]))
    left = list(rounds)

    def get(*_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(text=left.pop(0), raise_for_status=lambda: None)

    def sleep(_: float) -> None:
        if not left:
            raise KeyboardInterrupt

    monkeypatch.setenv("HFT_MONITOR_ONCE", "0")
    monkeypatch.delenv("HFT_MONITOR_ALERT_WEBHOOK", raising=False)
    monkeypatch.setattr(monitor, "logger", log)
    monkeypatch.setattr(monitor.clickhouse_connect, "get_client", lambda **_: client)
    monkeypatch.setattr(monitor.requests, "get", get)
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: 0.0, time_ns=lambda: 0, sleep=sleep))
    with pytest.raises(KeyboardInterrupt):
        monitor.main()
    return found


def _alerts(monkeypatch: pytest.MonkeyPatch, *rounds: str) -> list[str]:
    return [text for text in _said(monkeypatch, *rounds) if not text.startswith("Runtime monitor")]


def test_a_missing_safety_state_is_an_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _alerts(monkeypatch, 'stormguard_mode{strategy="a"} 0\n') == []
    assert _alerts(monkeypatch, "recorder_wal_writes_total 0\n") == ["stormguard_missing"]


def test_a_lasting_absence_is_told_once_and_again_after_it_came_back(monkeypatch: pytest.MonkeyPatch) -> None:
    present, missing = 'stormguard_mode{strategy="system"} 0\n', "recorder_wal_writes_total 0\n"

    assert _alerts(monkeypatch, missing, missing, present, missing) == ["stormguard_missing"] * 2


def test_the_monitor_never_says_ok_while_the_state_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    present, missing = 'stormguard_mode{strategy="system"} 0\n', "recorder_wal_writes_total 0\n"

    still = "Runtime monitor: StormGuard state still missing"
    assert _said(monkeypatch, missing, missing, missing) == ["stormguard_missing", still, still]
    assert _said(monkeypatch, missing, present) == ["stormguard_missing", "Runtime monitor OK"]


@pytest.mark.parametrize(
    ("now", "open_"),
    [
        ("2026-12-24T10:00", True),
        ("2026-12-24T14:20", False),
        ("2026-12-24T22:00", True),
        ("2026-12-26T03:00", True),
        ("2026-12-26T10:00", False),
        ("2026-12-28T03:00", False),
    ],
)
def test_the_fallback_hours_cover_the_night_session(monkeypatch: pytest.MonkeyPatch, now: str, open_: bool) -> None:
    """Thursday to Monday: the Friday night session runs until Saturday 05:00."""
    at = dt.datetime.fromisoformat(now).replace(tzinfo=TAIPEI)

    class _Clock(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return at

    def no_calendar() -> Any:
        raise ImportError("no calendar")

    monkeypatch.setattr("hft_platform.core.market_calendar.get_calendar", no_calendar)
    monkeypatch.setattr(dt, "datetime", _Clock)

    assert monitor._is_trading_hours_now("future") is open_
