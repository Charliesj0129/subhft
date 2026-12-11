import re
from pathlib import Path

import yaml
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.parser import text_string_to_metric_families

from hft_platform.observability import metrics_server


def test_partial_scrape_exposes_corruption_signal_when_collector_fails(monkeypatch):
    class BrokenCollector:
        def collect(self):
            raise TypeError("broken collector")

    class HealthyCollector:
        def collect(self):
            family = GaugeMetricFamily("healthy_unit01", "healthy")
            family.add_metric([], 1)
            yield family

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {BrokenCollector(): [], HealthyCollector(): []})
    response = []
    body = b"".join(metrics_server._collect_partial(lambda status, headers: response.append(status))).decode()
    samples = {
        sample.name: sample.value for family in text_string_to_metric_families(body) for sample in family.samples
    }

    assert response == ["200 OK"]
    assert samples["healthy_unit01"] == 1
    assert samples["hft_metrics_partial_scrape"] == 1


def test_partial_scrape_alert_reaches_both_configured_metrics_jobs():
    root = Path(__file__).resolve().parents[2]
    config = yaml.safe_load((root / "config/monitoring/prometheus.yml").read_text())
    loader = next(job for job in config["scrape_configs"] if job["job_name"] == "wal-loader")
    assert re.fullmatch(loader["metric_relabel_configs"][0]["regex"], "hft_metrics_partial_scrape")
    rules = yaml.safe_load((root / "config/monitoring/alerts/rules.yaml").read_text())
    rule = next(
        rule for group in rules["groups"] for rule in group["rules"] if rule.get("alert") == "MetricsPartialScrape"
    )
    assert rule["expr"] == "max_over_time(hft_metrics_partial_scrape[1m]) == 1"
    assert rule["labels"]["severity"] == "critical"


def test_metrics_app_reports_partial_then_returns_to_healthy_response(monkeypatch):
    class BrokenCollector:
        def collect(self):
            raise TypeError("broken collector")

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {BrokenCollector(): []})
    monkeypatch.setattr(metrics_server, "_corruption_logged", False)

    def broken_bake(*args):
        raise TypeError("broken collector")

    monkeypatch.setattr(metrics_server, "_bake_output", broken_bake)
    status = []
    partial = b"".join(metrics_server._resilient_metrics_app({}, lambda code, headers: status.append(code)))
    monkeypatch.setattr(metrics_server, "_bake_output", lambda *args: ("200 OK", [], b"healthy_metric 1\n"))
    healthy = b"".join(metrics_server._resilient_metrics_app({}, lambda code, headers: status.append(code)))

    assert status == ["200 OK", "200 OK"]
    assert b"hft_metrics_partial_scrape 1\n" in partial
    assert b"hft_metrics_partial_scrape" not in healthy


def test_partial_scrape_holds_registry_lock_while_collecting(monkeypatch):
    observed = []

    class Collector:
        def collect(self):
            observed.append(metrics_server.registry_rw_lock._is_owned())
            family = GaugeMetricFamily("unit01_lock_probe", "probe")
            family.add_metric([], 1)
            yield family

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {Collector(): []})
    metrics_server._collect_partial(lambda status, headers: None)
    assert observed == [True]
