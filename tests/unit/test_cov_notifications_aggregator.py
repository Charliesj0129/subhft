"""Coverage tests for notifications/aggregator.py window expiry handling."""

from __future__ import annotations

from hft_platform.notifications.aggregator import AlertAggregator
from hft_platform.notifications.alert import Alert, AlertSeverity

WINDOW_NS = 100


def _alert(ts_ns: int, key: str = "feed_gap") -> Alert:
    return Alert(
        alert_id=f"a-{ts_ns}",
        severity=AlertSeverity.WARN,
        category="feed",
        source="feed_adapter",
        title="Feed gap",
        detail="no ticks",
        ts_ns=ts_ns,
        dedup_key=key,
        metadata=None,
    )


def test_flush_keeps_window_that_has_not_expired():
    agg = AlertAggregator(window_ns=WINDOW_NS)
    first = _alert(1000)
    assert agg.process(first) is first
    assert agg.process(_alert(1050)) is None

    assert agg.flush_expired(1099) == []

    assert agg.process(_alert(1060)) is None


def test_flush_at_exact_window_end_does_not_expire_window():
    agg = AlertAggregator(window_ns=WINDOW_NS)
    agg.process(_alert(1000))
    agg.process(_alert(1010))

    assert agg.flush_expired(1100) == []

    summaries = agg.flush_expired(1101)
    assert [s.suppressed_count for s in summaries] == [1]


def test_flush_drops_expired_window_without_suppressed_alerts_and_emits_no_summary():
    agg = AlertAggregator(window_ns=WINDOW_NS)
    agg.process(_alert(1000))

    assert agg.flush_expired(2000) == []

    again = _alert(1050)
    assert agg.process(again) is again


def test_flush_reports_only_expired_windows_with_suppressed_alerts():
    agg = AlertAggregator(window_ns=WINDOW_NS)
    agg.process(_alert(1000, key="expired_many"))
    agg.process(_alert(1010, key="expired_many"))
    agg.process(_alert(1020, key="expired_many"))
    agg.process(_alert(1000, key="expired_single"))
    agg.process(_alert(1500, key="live"))
    agg.process(_alert(1510, key="live"))

    summaries = agg.flush_expired(1200)

    assert [(s.dedup_key, s.suppressed_count) for s in summaries] == [("expired_many", 2)]
    assert summaries[0].window_start_ns == 1000
    assert summaries[0].window_end_ns == 1100
    assert summaries[0].first_alert.ts_ns == 1000
    assert agg.process(_alert(1520, key="live")) is None
    fresh = _alert(1030, key="expired_single")
    assert agg.process(fresh) is fresh
