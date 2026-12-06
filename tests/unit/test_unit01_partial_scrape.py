from prometheus_client.core import GaugeMetricFamily
from prometheus_client.parser import text_string_to_metric_families

from hft_platform.observability import metrics_server


def test_partial_scrape_preserves_escaped_label_values(monkeypatch):
    value = 'quote" slash\\ newline\nend'

    class Collector:
        def collect(self):
            family = GaugeMetricFamily("unit01_label", "label", labels=["reason"])
            family.add_metric([value], 1)
            yield family

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {Collector(): []})
    body = b"".join(metrics_server._collect_partial(lambda status, headers: None)).decode()
    samples = [
        sample
        for family in text_string_to_metric_families(body)
        for sample in family.samples
        if sample.name == "unit01_label"
    ]
    assert [(sample.labels["reason"], sample.value) for sample in samples] == [(value, 1)]


def test_partial_scrape_discards_collector_that_fails_after_first_family(monkeypatch):
    class Collector:
        def collect(self):
            family = GaugeMetricFamily("incomplete_family", "incomplete")
            family.add_metric([], 1)
            yield family
            raise TypeError("broken collector")

    monkeypatch.setattr(metrics_server.REGISTRY, "_collector_to_names", {Collector(): []})
    body = b"".join(metrics_server._collect_partial(lambda status, headers: None)).decode()
    assert "incomplete_family" not in body
    assert "# skipped 1 corrupted collector(s)" in body
