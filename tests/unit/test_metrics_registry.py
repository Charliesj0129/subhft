import builtins
import sys

from prometheus_client import REGISTRY, Counter

from hft_platform.observability.metrics import MetricsRegistry, _unregister_metric_prefixes
from tests.metrics_registry import new_metrics, reset_metrics


def test_order_path_gauge_defaults_enabled_before_startup():
    registry = new_metrics()
    assert registry.order_path_enabled._value.get() == 1
    assert REGISTRY.get_sample_value(registry.order_path_enabled._name) == 1


def test_order_path_gauge_reinitializes_enabled_after_disabled():
    registry = new_metrics()
    registry.order_path_enabled.set(0)
    replacement = new_metrics()
    assert replacement.order_path_enabled._value.get() == 1
    assert REGISTRY.get_sample_value(replacement.order_path_enabled._name) == 1


def test_unregister_metric_prefixes_removes():
    counter = Counter("test_prefix_metric_total", "doc")
    assert "test_prefix_metric_total" in REGISTRY._names_to_collectors  # type: ignore[attr-defined]
    _unregister_metric_prefixes(["test_prefix_metric"])
    assert "test_prefix_metric_total" not in REGISTRY._names_to_collectors  # type: ignore[attr-defined]
    assert "test_prefix_metric_created" not in REGISTRY._names_to_collectors  # type: ignore[attr-defined]


def test_metrics_registry_system_metrics(monkeypatch):
    class DummyVM:
        percent = 42.0

    class DummyPsutil:
        @staticmethod
        def cpu_percent():
            return 12.5

        @staticmethod
        def virtual_memory():
            return DummyVM()

    monkeypatch.setitem(sys.modules, "psutil", DummyPsutil)
    reset_metrics()
    registry = MetricsRegistry.get()
    assert hasattr(registry, "system_cpu_usage")
    registry.update_system_metrics()


def test_metrics_registry_import_error(monkeypatch):
    original_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("no psutil")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    reset_metrics()
    registry = MetricsRegistry.get()
    assert not hasattr(registry, "system_cpu_usage")


def test_metrics_registry_update_system_metrics_handles_error(monkeypatch):
    class BadPsutil:
        @staticmethod
        def cpu_percent():
            raise RuntimeError("boom")

    monkeypatch.setitem(sys.modules, "psutil", BadPsutil)
    reset_metrics()
    registry = MetricsRegistry.get()
    # Should not raise even when psutil throws
    registry.update_system_metrics()
    assert registry is not None


def test_unregister_metric_prefixes_handles_keyerror(monkeypatch):
    Counter("test_prefix_keyerror_total", "doc")

    def raise_keyerror(_collector):
        raise KeyError("missing")

    monkeypatch.setattr(REGISTRY, "unregister", raise_keyerror)
    # Should not raise even when unregister throws KeyError
    _unregister_metric_prefixes(["test_prefix_keyerror"])
    assert "test_prefix_keyerror_total" in REGISTRY._names_to_collectors  # type: ignore[attr-defined]


def test_metrics_registry_has_process_raw_error_total():
    """MetricsRegistry exposes process_raw_error_total counter for LOB/feature/publish errors."""
    reset_metrics()
    registry = MetricsRegistry.get()
    assert hasattr(registry, "process_raw_error_total")
    # Verify it is callable for incrementing (has .inc())
    assert callable(registry.process_raw_error_total.inc)
