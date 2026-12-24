"""Coverage tests for notifications/dispatcher.py notify_* entry points on both delivery paths."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hft_platform.notifications import dispatcher as dispatcher_mod
from hft_platform.notifications import templates
from hft_platform.notifications.alert import AlertSeverity
from hft_platform.notifications.dispatcher import NotificationDispatcher

NOW_NS = 1_700_000_000_000_000_000

SHADOW_KWARGS = {
    "date_str": "2026-12-17",
    "intent_count": 12,
    "buys": 7,
    "sells": 5,
    "simulated_pnl_ntd": -340,
    "latency_p50_ms": 1.5,
    "latency_p95_ms": 4.25,
    "latency_p99_ms": 9.0,
    "reconnect_count": 2,
    "queue_peak_pct": 31,
    "rss_gb": 1.75,
    "storm_guard_state": "NORMAL",
}

CASES = {
    "position_stuck": {
        "method": "notify_position_stuck",
        "kwargs": {"strategy_id": "r47", "symbol": "TMFL6", "net_qty": -2, "age_s": 605, "unrealized_ntd": -1500},
        "render": templates.render_position_stuck,
        "severity": AlertSeverity.CRITICAL,
        "category": "risk",
        "source": "position_stuck_monitor",
        "title": "Position stuck: r47/TMFL6 605s",
        "dedup_key": "position_stuck:r47:TMFL6",
        "metadata": {"strategy_id": "r47", "symbol": "TMFL6", "net_qty": -2, "age_s": 605},
        "critical": True,
    },
    "symbol_reload_failed": {
        "method": "notify_symbol_reload_failed",
        "kwargs": {"reason": "exceeds_limit", "count": 1500, "limit": 1000},
        "render": templates.render_symbol_reload_failed,
        "severity": AlertSeverity.CRITICAL,
        "category": "infra",
        "source": "symbol_reload",
        "title": "Symbol reload FAILED (exceeds_limit)",
        "dedup_key": "symbol_reload:exceeds_limit",
        "metadata": {"reason": "exceeds_limit", "count": 1500, "limit": 1000},
        "critical": True,
    },
    "subscription_truncated_with_conn": {
        "method": "notify_subscription_truncated",
        "kwargs": {"reason": "conn_limit", "requested": 300, "subscribed": 200, "limit": 200, "conn_id": "2"},
        "render": templates.render_subscription_truncated,
        "severity": AlertSeverity.WARN,
        "category": "infra",
        "source": "quote_subscription",
        "title": "Quote subscription TRUNCATED (conn_limit, conn=2)",
        "dedup_key": "subscription_truncated:conn_limit:2",
        "metadata": {
            "reason": "conn_limit",
            "conn_id": "2",
            "shard_size": 300,
            "subscribed_this_facade": 200,
            "per_conn_limit": 200,
        },
        "critical": False,
    },
    "subscription_truncated_without_conn": {
        "method": "notify_subscription_truncated",
        "kwargs": {"reason": "conn_limit", "requested": 300, "subscribed": 200, "limit": 200},
        "render": templates.render_subscription_truncated,
        "severity": AlertSeverity.WARN,
        "category": "infra",
        "source": "quote_subscription",
        "title": "Quote subscription TRUNCATED (conn_limit, conn=_)",
        "dedup_key": "subscription_truncated:conn_limit:_",
        "metadata": {
            "reason": "conn_limit",
            "conn_id": None,
            "shard_size": 300,
            "subscribed_this_facade": 200,
            "per_conn_limit": 200,
        },
        "critical": False,
    },
    "session_phase": {
        "method": "notify_session_phase",
        "kwargs": {"track": "futures_day", "old_phase": "PRE_OPEN", "new_phase": "OPEN"},
        "render": templates.render_session_phase,
        "severity": AlertSeverity.INFO,
        "category": "ops",
        "source": "session_governor",
        "title": "Session [futures_day]: PRE_OPEN → OPEN",
        "dedup_key": None,
        "metadata": {"track": "futures_day", "old_phase": "PRE_OPEN", "new_phase": "OPEN"},
        "critical": False,
    },
    "autonomy_daily_summary": {
        "method": "notify_autonomy_daily_summary",
        "kwargs": {"date_str": "2026-12-17", "transitions": 6, "halts": 1, "flatten_count": 2, "manual_rearms": 3},
        "render": templates.render_autonomy_daily_summary,
        "severity": AlertSeverity.INFO,
        "category": "ops",
        "source": "autonomy_monitor",
        "title": "Autonomy daily summary: 2026-12-17",
        "dedup_key": None,
        "metadata": {"date_str": "2026-12-17", "transitions": 6, "halts": 1},
        "critical": False,
    },
    "shadow_daily_report": {
        "method": "notify_shadow_daily_report",
        "kwargs": SHADOW_KWARGS,
        "render": templates.render_shadow_daily_report,
        "severity": AlertSeverity.INFO,
        "category": "ops",
        "source": "shadow_mode",
        "title": "Shadow daily report: 2026-12-17",
        "dedup_key": None,
        "metadata": SHADOW_KWARGS,
        "critical": False,
    },
}

CASE_IDS = list(CASES)


@pytest.fixture(autouse=True)
def fixed_clock_and_ids(monkeypatch):
    monkeypatch.setattr(dispatcher_mod, "timebase", SimpleNamespace(now_ns=lambda: NOW_NS))
    monkeypatch.setattr(dispatcher_mod, "_make_alert_id", lambda: "alert-01")


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", CASE_IDS)
async def test_router_path_emits_alert_with_expected_fields(case_id):
    case = CASES[case_id]
    sender = AsyncMock()
    router = AsyncMock()
    dispatcher = NotificationDispatcher(sender=sender)
    dispatcher._alert_router = router

    await getattr(dispatcher, case["method"])(**case["kwargs"])

    router.emit.assert_awaited_once()
    alert = router.emit.await_args.args[0]
    assert alert.alert_id == "alert-01"
    assert alert.severity == case["severity"]
    assert alert.category == case["category"]
    assert alert.source == case["source"]
    assert alert.title == case["title"]
    assert alert.dedup_key == case["dedup_key"]
    assert alert.ts_ns == NOW_NS
    assert alert.metadata == case["metadata"]
    assert alert.detail == case["render"](**case["kwargs"])
    sender.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", CASE_IDS)
async def test_legacy_path_sends_rendered_message_with_matching_criticality(case_id):
    case = CASES[case_id]
    sender = AsyncMock()
    fallback = AsyncMock()
    dispatcher = NotificationDispatcher(sender=sender, fallback_sender=fallback)
    expected_message = case["render"](**case["kwargs"])

    await getattr(dispatcher, case["method"])(**case["kwargs"])

    sender.send.assert_awaited_once_with(expected_message, critical=case["critical"])
    if case["critical"]:
        fallback.send.assert_awaited_once_with(expected_message)
    else:
        fallback.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_position_stuck_without_unrealized_pnl_omits_pnl_line():
    sender = AsyncMock()
    dispatcher = NotificationDispatcher(sender=sender)

    await dispatcher.notify_position_stuck(strategy_id="r47", symbol="TMFL6", net_qty=1, age_s=90)

    message = sender.send.await_args.args[0]
    assert "未實現損益" not in message
    assert "方向: LONG" in message
    assert sender.send.await_args.kwargs == {"critical": True}


@pytest.mark.asyncio
async def test_critical_legacy_delivery_survives_failing_fallback_channel():
    sender = AsyncMock()
    fallback = AsyncMock()
    fallback.send.side_effect = RuntimeError("webhook down")
    dispatcher = NotificationDispatcher(sender=sender, fallback_sender=fallback)

    await dispatcher.notify_symbol_reload_failed(reason="parse_error", count=0, limit=1000)

    sender.send.assert_awaited_once()
    fallback.send.assert_awaited_once()
