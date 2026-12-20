"""Coverage tests for notifications/alert.py SilenceRule.matches rejection paths."""

from __future__ import annotations

import pytest

from hft_platform.notifications.alert import Alert, AlertSeverity, SilenceRule


def _alert(**overrides: object) -> Alert:
    fields: dict[str, object] = {
        "alert_id": "a1",
        "severity": AlertSeverity.WARN,
        "category": "feed",
        "source": "feed_adapter",
        "title": "Feed gap",
        "detail": "no ticks",
        "ts_ns": 500,
        "dedup_key": None,
        "metadata": None,
    }
    fields.update(overrides)
    return Alert(**fields)


def _rule(**overrides: object) -> SilenceRule:
    fields: dict[str, object] = {
        "rule_id": "r1",
        "category": "feed",
        "source": "feed_adapter",
        "severity_max": AlertSeverity.WARN,
        "start_ns": 100,
        "end_ns": 1000,
        "reason": "maintenance",
    }
    fields.update(overrides)
    return SilenceRule(**fields)


def test_rule_matching_every_criterion_silences_alert():
    assert _rule().matches(_alert()) is True


@pytest.mark.parametrize(
    "alert_overrides",
    [
        {"category": "risk"},
        {"source": "risk_engine"},
        {"severity": AlertSeverity.CRITICAL},
        {"ts_ns": 99},
        {"ts_ns": 1001},
    ],
    ids=["category", "source", "severity", "before_start", "after_end"],
)
def test_rule_does_not_silence_alert_outside_its_criteria(alert_overrides):
    assert _rule().matches(_alert(**alert_overrides)) is False


def test_rule_wildcards_match_any_category_and_source():
    rule = _rule(category=None, source=None)

    assert rule.matches(_alert(category="risk", source="risk_engine")) is True


def test_rule_with_zero_end_never_expires():
    rule = _rule(end_ns=0)

    assert rule.matches(_alert(ts_ns=10**18)) is True


def test_rule_window_bounds_are_inclusive():
    rule = _rule()

    assert rule.matches(_alert(ts_ns=100)) is True
    assert rule.matches(_alert(ts_ns=1000)) is True
