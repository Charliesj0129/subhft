"""Every external series an alert reads has a scrape job that collects it.

A rule over a series nobody scrapes evaluates to an empty vector and never fires; Prometheus reports no error.
node-exporter was unscrapable from 2026-07 to 2026-10-22 and HostDiskSpace* could not fire when the disk filled.
AlertDeliveryFailing reads alertmanager_notifications_failed_total, which only exists in Prometheus if
config/monitoring/prometheus.yml scrapes Alertmanager: without the job the alert reads as permanently healthy at the
moment alert delivery is the thing that is broken.

Scope: wiring only (rule -> scrape job -> compose service). PromQL behaviour is in the promtool files
(config/monitoring/alerts/alert_delivery_health_test.yaml).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS_YML = ROOT / "config" / "monitoring" / "prometheus.yml"
COMPOSE_YML = ROOT / "docker-compose.yml"
RULE_DIR = ROOT / "config" / "monitoring" / "alerts"

# Metric-name prefix of a series this repository does not export -> the scrape job that must collect it.
EXTERNAL_PREFIX_JOBS = {"alertmanager_": "alertmanager", "node_": "node"}

_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|`[^`]*`')
_COMMENT = re.compile(r"#[^\n]*")


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def scrape_jobs(config: dict[str, Any]) -> dict[str, list[str]]:
    """Job name -> static targets, for every scrape_configs entry."""
    jobs: dict[str, list[str]] = {}
    for job in config.get("scrape_configs", []) or []:
        targets: list[str] = []
        for static in job.get("static_configs", []) or []:
            targets.extend(static.get("targets", []) or [])
        jobs[job["job_name"]] = targets
    return jobs


def _read_series(expr: str) -> set[str]:
    text = _QUOTED.sub(" ", _COMMENT.sub(" ", expr))
    return set(re.findall(r"[A-Za-z_:][A-Za-z0-9_:]*", text))


def alerts_reading_unscraped_series(rules: list[dict[str, Any]], jobs: set[str]) -> list[str]:
    """One finding per alert or recording rule that reads an external series whose scrape job is missing."""
    findings = []
    for rule in rules:
        label = rule.get("alert") or rule.get("record")
        for name in sorted(_read_series(str(rule.get("expr", "")))):
            for prefix, job in EXTERNAL_PREFIX_JOBS.items():
                if name.startswith(prefix) and job not in jobs:
                    findings.append(f"{label} reads {name} but prometheus.yml has no scrape job {job!r}")
    return findings


def _all_rules() -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for path in sorted(RULE_DIR.glob("*.y*ml")):
        if path.name.endswith("_test.yaml") or path.name.startswith("alertmanager"):
            continue
        for group in (_load(path) or {}).get("groups", []) or []:
            rules.extend(group.get("rules", []) or [])
    return rules


def test_every_external_series_an_alert_reads_has_a_scrape_job() -> None:
    jobs = set(scrape_jobs(_load(PROMETHEUS_YML)))
    rules = _all_rules()
    reads = {name for rule in rules for name in _read_series(str(rule.get("expr", "")))}
    # The check must be looking at something: the alert-delivery rule and the host-disk rules.
    assert any(name.startswith("alertmanager_") for name in reads)
    assert any(name.startswith("node_") for name in reads)
    assert alerts_reading_unscraped_series(rules, jobs) == []


def test_the_check_reports_a_rule_whose_scrape_job_is_missing() -> None:
    rules = [
        {"alert": "AlertDeliveryFailing", "expr": "increase(alertmanager_notifications_failed_total[10m]) > 0"},
        {"alert": "Disk", "expr": 'node_filesystem_avail_bytes{job="node"} < 1'},
        {"alert": "Quoted", "expr": 'up{job="alertmanager_like"} == 0  # alertmanager_notes'},
    ]
    assert alerts_reading_unscraped_series(rules, {"node"}) == [
        "AlertDeliveryFailing reads alertmanager_notifications_failed_total but prometheus.yml has no scrape job"
        " 'alertmanager'"
    ]
    assert alerts_reading_unscraped_series(rules, {"node", "alertmanager"}) == []


def test_the_alertmanager_scrape_target_is_the_one_prometheus_sends_alerts_to() -> None:
    config = _load(PROMETHEUS_YML)
    scraped = scrape_jobs(config)["alertmanager"]
    notified = [
        target
        for manager in config["alerting"]["alertmanagers"]
        for static in manager.get("static_configs", [])
        for target in static.get("targets", [])
    ]
    assert notified, "prometheus.yml has no alerting.alertmanagers target"
    assert scraped == notified


def test_every_static_scrape_target_is_a_compose_service_on_the_shared_network() -> None:
    services = set(_load(COMPOSE_YML)["services"])
    unknown = {
        f"{job}: {target}"
        for job, targets in scrape_jobs(_load(PROMETHEUS_YML)).items()
        for target in targets
        if target.rsplit(":", 1)[0] not in services
    }
    assert not unknown, (
        f"scrape targets that are not docker-compose.yml services (Prometheus cannot resolve them): {unknown}"
    )
