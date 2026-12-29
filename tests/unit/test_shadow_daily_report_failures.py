"""scripts/shadow_daily_report.py: a query that failed is not a day without orders."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import shadow_daily_report  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path


def _run(monkeypatch: pytest.MonkeyPatch, *, down: bool) -> tuple[int, int]:
    """The exit code, and how many reports were saved or sent."""
    reported: list[object] = []

    def execute(sql: str, params: dict[str, Any]) -> list[tuple[Any, ...]]:
        if down:
            raise RuntimeError("query failed")
        return []

    async def notify(self: Any, **fields: Any) -> None:
        reported.append(fields)

    monkeypatch.setitem(
        sys.modules, "clickhouse_driver", SimpleNamespace(Client=lambda **_: SimpleNamespace(execute=execute))
    )
    monkeypatch.setattr(shadow_daily_report, "save_evidence_pack", lambda *args: reported.append(args))
    monkeypatch.setattr("hft_platform.notifications.NotificationDispatcher.notify_shadow_daily_report", notify)
    monkeypatch.setattr(sys, "argv", ["shadow_daily_report.py", "--date", "2026-04-22"])
    try:
        code = shadow_daily_report.main()
    except SystemExit as exc:
        code = exc.code
    return int(code or 0), len(reported)


def test_a_failed_query_reports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run(monkeypatch, down=False) == (0, 2)

    code, reports = _run(monkeypatch, down=True)
    assert reports == 0
    assert code != 0
