"""Coverage tests for notifications/escalation.py mark_escalated on unknown alerts."""

from __future__ import annotations

from hft_platform.notifications.alert import Alert, AlertSeverity
from hft_platform.notifications.escalation import EscalationTracker


def _alert(alert_id: str = "a1") -> Alert:
    return Alert(
        alert_id=alert_id,
        severity=AlertSeverity.CRITICAL,
        category="risk",
        source="risk_engine",
        title="Margin critical",
        detail="reduce-only",
        ts_ns=1000,
        dedup_key=None,
        metadata=None,
    )


def test_mark_escalated_for_unknown_alert_changes_nothing():
    tracker = EscalationTracker(intervals_ns=[100], max_escalations=3)
    alert = _alert()
    tracker.track(alert)

    tracker.mark_escalated("missing", 5000)

    assert tracker.is_tracked("missing") is False
    assert tracker.get_due(1100) == [alert]
    assert tracker.get_due(1099) == []


def test_mark_escalated_on_untracked_tracker_does_not_create_entry():
    tracker = EscalationTracker()

    tracker.mark_escalated("a1", 5000)

    assert tracker.is_tracked("a1") is False
    assert tracker.get_due(10**18) == []


def test_mark_escalated_pushes_next_due_time_for_tracked_alert_only():
    tracker = EscalationTracker(intervals_ns=[100], max_escalations=3)
    first, second = _alert("a1"), _alert("a2")
    tracker.track(first)
    tracker.track(second)

    tracker.mark_escalated("a1", 1100)

    assert tracker.get_due(1150) == [second]
    assert tracker.get_due(1200) == [first, second]
