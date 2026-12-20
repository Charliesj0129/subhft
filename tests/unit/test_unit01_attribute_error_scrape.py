from prometheus_client import CollectorRegistry
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.parser import text_string_to_metric_families

from hft_platform.observability import metrics_server


def test_scrape_attribute_error_preserves_healthy_metrics_and_signals_partial(monkeypatch):
    class BrokenCollector:
        def collect(self):
            raise AttributeError("corrupted collector")

    class HealthyCollector:
        def collect(self):
            family = GaugeMetricFamily("unit01_healthy", "healthy collector")
            family.add_metric([], 1)
            yield family

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {BrokenCollector(): [], HealthyCollector(): []})
    monkeypatch.setattr(metrics_server, "_corruption_logged", False)

    def broken_bake(*args):
        raise AttributeError("corrupted collector")

    monkeypatch.setattr(metrics_server, "_bake_output", broken_bake)
    statuses = []
    body = b"".join(metrics_server._resilient_metrics_app({}, lambda status, headers: statuses.append(status))).decode()
    samples = {
        sample.name: sample.value for family in text_string_to_metric_families(body) for sample in family.samples
    }

    assert statuses == ["200 OK"]
    assert samples["unit01_healthy"] == 1
    assert samples["hft_metrics_partial_scrape"] == 1
    assert "# skipped 1 corrupted collector(s)" in body


def test_partial_scrape_includes_collector_without_registered_names(monkeypatch):
    class DynamicCollector:
        def describe(self):
            return []

        def collect(self):
            family = GaugeMetricFamily("unit01_dynamic", "dynamic family")
            family.add_metric([], 7)
            yield family

    class BrokenCollector:
        def describe(self):
            return []

        def collect(self):
            raise TypeError("corrupted collector")

    registry = CollectorRegistry(target_info={"service": 'dynamic"labels'})
    registry.register(DynamicCollector())
    registry.register(BrokenCollector())
    monkeypatch.setattr(metrics_server, "REGISTRY", registry)
    monkeypatch.setattr(metrics_server, "_corruption_logged", False)
    statuses = []
    body = b"".join(metrics_server._resilient_metrics_app({}, lambda status, headers: statuses.append(status))).decode()
    samples = {
        sample.name: sample.value for family in text_string_to_metric_families(body) for sample in family.samples
    }
    target_labels = [
        sample.labels
        for family in text_string_to_metric_families(body)
        for sample in family.samples
        if sample.name == "target_info"
    ]

    assert statuses == ["200 OK"]
    assert samples["unit01_dynamic"] == 7
    assert samples["hft_metrics_partial_scrape"] == 1
    assert target_labels == [{"service": 'dynamic"labels'}]
    assert "# skipped 1 corrupted collector(s)" in body
