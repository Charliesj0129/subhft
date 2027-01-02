"""scripts/monitor_runtime_health.py: a lasting HALT is one event, told again now and then, not every round."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from scripts import monitor_runtime_health as monitor

ROUND_S = 10


def _told(monkeypatch: pytest.MonkeyPatch, levels: list[int | None]) -> list[tuple[int, str, Any]]:
    """(second, alert type or message, value) for one StormGuard level per round; None is a failed scrape."""
    told: list[tuple[int, str, Any]] = []
    clock = {"round": 0}

    def now() -> int:
        return clock["round"] * ROUND_S

    def say(text: str, **fields: Any) -> None:
        told.append((now(), str(fields.get("type", text)), fields.get("value")))

    def get(*_: Any, **__: Any) -> SimpleNamespace:
        level = levels[clock["round"]]
        if level is None:
            raise OSError("engine is down")
        return SimpleNamespace(text=f'stormguard_mode{{strategy="system"}} {level}\n', raise_for_status=lambda: None)

    def sleep(_: float) -> None:
        clock["round"] += 1
        if clock["round"] == len(levels):
            raise KeyboardInterrupt

    client = SimpleNamespace(query=lambda *_, **__: SimpleNamespace(result_rows=[]))
    monkeypatch.setenv("HFT_MONITOR_ONCE", "0")
    monkeypatch.delenv("HFT_MONITOR_ALERT_WEBHOOK", raising=False)
    monkeypatch.setattr(monitor, "logger", SimpleNamespace(warning=say, info=say))
    monkeypatch.setattr(monitor.clickhouse_connect, "get_client", lambda **_: client)
    monkeypatch.setattr(monitor.requests, "get", get)
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=now, time_ns=lambda: now() * 10**9, sleep=sleep))
    with pytest.raises(KeyboardInterrupt):
        monitor.main()
    return told


def test_a_lasting_halt_is_told_at_once_and_then_every_fifteen_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _told(monkeypatch, [3] * 200) == [(0, "stormguard", 3), (900, "stormguard", 3), (1_800, "stormguard", 3)]


def test_every_change_of_level_is_told_and_ok_only_when_it_is_over(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = "Runtime monitor OK"
    assert _told(monkeypatch, [0, 2, 2, 3, 3, 0, 3]) == [
        (0, ok, None),
        (10, "stormguard", 2),
        (30, "stormguard", 3),
        (50, ok, None),
        (60, "stormguard", 3),
    ]


def test_a_failed_scrape_is_told_and_does_not_restart_the_halt(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _told(monkeypatch, [3, None, 3]) == [(0, "stormguard", 3), (10, "metrics_fetch", None)]
