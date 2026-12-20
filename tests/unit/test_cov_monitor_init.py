"""Lazy export behaviour of the monitor package."""

from __future__ import annotations

import types

import pytest

import hft_platform.monitor as monitor

_EXPORTS = ("MonitorEngine", "MonitorLivePublisher", "run_monitor")


@pytest.fixture(autouse=True)
def _clean_lazy_globals():
    for name in _EXPORTS:
        vars(monitor).pop(name, None)
    yield
    for name in _EXPORTS:
        vars(monitor).pop(name, None)


@pytest.mark.parametrize(
    ("name", "module_name"),
    [
        ("MonitorEngine", "hft_platform.monitor._engine"),
        ("MonitorLivePublisher", "hft_platform.monitor._redis_publish"),
        ("run_monitor", "hft_platform.monitor._tui"),
    ],
)
def test_lazy_export_imports_owner_module_and_caches_value(monkeypatch, name, module_name):
    sentinel = object()
    imported: list[str] = []

    def fake_import(requested: str) -> types.SimpleNamespace:
        imported.append(requested)
        return types.SimpleNamespace(**{name: sentinel})

    monkeypatch.setattr(monitor, "import_module", fake_import)

    assert getattr(monitor, name) is sentinel
    assert imported == [module_name]
    assert vars(monitor)[name] is sentinel

    assert getattr(monitor, name) is sentinel
    assert imported == [module_name]


def test_unknown_attribute_raises_attribute_error_naming_module():
    with pytest.raises(AttributeError, match="has no attribute 'nope'") as info:
        monitor.nope
    assert "hft_platform.monitor" in str(info.value)


def test_all_lists_the_lazy_exports():
    assert tuple(monitor.__all__) == _EXPORTS
