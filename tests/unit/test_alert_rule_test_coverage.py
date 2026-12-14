"""Every alert rule must have a promtool unit test that makes it fire.

An alert nobody has ever seen fire can be wrong in ways only evaluation shows: a misspelled series, a label that
breaks the aggregation, a `for:` longer than the condition can last. ExecFillDataLossDetected read a series nothing
exported for weeks. promtool `test rules` evaluates the rule on synthetic series; an alert counts as tested only when
some case in a config/monitoring/alerts/*_test.yaml expects it to FIRE (a non-empty exp_alerts). A quiet-only case
does not count.

Untested alerts are listed in UNTESTED_BASELINE below. The list may only shrink: a new alert must come with
a firing test, and an alert that gains one must leave the list, so the remaining gap is always exact.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ALERTS_DIR = REPO_ROOT / "config" / "monitoring" / "alerts"
UNTESTED_BASELINE = frozenset(
    {
        "AlphaSignalSilent",
        "AutonomyStateTransition",
        "CallbackParseMissDetected",
        "ContractEventCallbackUnregistered",
        "ContractsStaleVsBrokerAnnouncement",
        "EventLoopLagHigh",
        "ExecutionRouterLagP99High",
        "FeaturePlaneLatencyP99High",
        "FeaturePlaneUpdateErrorRatioHigh",
        "FeatureQualityFlagsSpike",
        "FeedReconnectExceptionDetected",
        "FeedReconnectFailureRatioHigh",
        "FeedReconnectTimeoutDetected",
        "FeedResubscribeFailing",
        "FeedSessionConflictDetected",
        "FeedSubscriptionPermanentlyFailed",
        "FeedTimeSkewCritical",
        "GatewayDispatchLatencyP99High",
        "GatewayIntentChannelDepthHigh",
        "HighRejectRate",
        "HostDiskSpaceWarn",
        "LokiDown",
        "OrphanedFillDetected",
        "PortfolioRealizedGivebackInfo",
        "QueueDepthSpike",
        "QuoteFacadeLoggedOut",
        "QuoteWatchdogCallbackReregisterHigh",
        "RawQueueDropsDetected",
        "RecorderDeadLetterQueueNonEmpty",
        "RecorderInsertFailedRatioHigh",
        "RecorderInsertRetryRatioHigh",
        "ReplayParityDailyJobStale",
        "ReplayParityPreRecorder",
        "ReplayParityShadowDegraded",
        "ReplayParitySimDegraded",
        "ResearchDataTooLarge",
        "SSDWearLevelLow",
        "ShioajiCaExpiringSoon",
        "ShioajiCallbackIngressLatencyP99High",
        "ShioajiLoginFailuresDetected",
        "ShioajiPendingQuoteStall",
        "ShioajiSessionLockConflictDetected",
        "StrategyExceptionsRateHigh",
        "StrategyHoldsPositionButEmitsNoIntents",
        "WALBacklogFilesHigh",
        "WALDrainETAHigh",
        "WALReplayErrorsDetected",
        "WALReplayLagHigh",
    }
)


def defined_alerts(alerts_dir: Path) -> dict[str, str]:
    alerts: dict[str, str] = {}
    for path in sorted(alerts_dir.glob("*.y*ml")):
        if path.name.endswith("_test.yaml") or path.name.startswith("alertmanager"):
            continue
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("groups", []) or []:
            for rule in group.get("rules", []) or []:
                if "alert" in rule:
                    alerts[rule["alert"]] = str((rule.get("labels") or {}).get("severity", ""))
    return alerts


def alerts_with_firing_case(alerts_dir: Path) -> set[str]:
    fired: set[str] = set()
    for path in sorted(alerts_dir.glob("*_test.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for group in doc.get("tests", []) or []:
            for case in group.get("alert_rule_test", []) or []:
                if case.get("exp_alerts"):
                    fired.add(case["alertname"])
    return fired


def coverage_problems(alerts: dict[str, str], fired: set[str], baseline: set[str]) -> list[str]:
    untested = set(alerts) - fired
    problems = [f"{name} has no promtool case that makes it fire" for name in sorted(untested - baseline)]
    problems += [f"{name} now has a firing test: remove it from the baseline" for name in sorted(baseline & fired)]
    problems += [f"{name} is in the baseline but no rule defines it" for name in sorted(baseline - set(alerts))]
    return problems


def test_every_alert_has_a_firing_promtool_test_or_is_in_the_shrinking_baseline() -> None:
    alerts = defined_alerts(ALERTS_DIR)
    assert len(alerts) > 100
    assert coverage_problems(alerts, alerts_with_firing_case(ALERTS_DIR), set(UNTESTED_BASELINE)) == []


def test_no_critical_alert_is_left_without_a_firing_test() -> None:
    alerts = defined_alerts(ALERTS_DIR)
    critical_untested = sorted(name for name in UNTESTED_BASELINE if alerts.get(name) == "critical")
    assert critical_untested == []


def test_gate_reports_new_untested_stale_and_unknown_entries(tmp_path: Path) -> None:
    (tmp_path / "rules.yaml").write_text(
        "groups:\n- name: g\n  rules:\n"
        "  - alert: Old\n    expr: a > 0\n    labels: {severity: warning}\n"
        "  - alert: New\n    expr: b > 0\n    labels: {severity: critical}\n"
        "  - alert: Covered\n    expr: c > 0\n",
        encoding="utf-8",
    )
    (tmp_path / "area_test.yaml").write_text(
        "rule_files: [rules.yaml]\ntests:\n- interval: 1m\n  input_series: []\n  alert_rule_test:\n"
        "  - eval_time: 1m\n    alertname: Covered\n    exp_alerts: [{exp_labels: {}}]\n"
        "  - eval_time: 1m\n    alertname: New\n    exp_alerts: []\n",
        encoding="utf-8",
    )
    alerts = defined_alerts(tmp_path)
    fired = alerts_with_firing_case(tmp_path)

    assert fired == {"Covered"}
    assert coverage_problems(alerts, fired, {"Old", "Covered", "Gone"}) == [
        "New has no promtool case that makes it fire",
        "Covered now has a firing test: remove it from the baseline",
        "Gone is in the baseline but no rule defines it",
    ]
    assert coverage_problems(alerts, fired, {"Old", "New"}) == []
