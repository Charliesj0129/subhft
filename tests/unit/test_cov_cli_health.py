"""Coverage tests for hft_platform.cli._health: probe success paths and the text report."""

from __future__ import annotations

import urllib.request
from argparse import Namespace

import pytest

from hft_platform.cli import _health


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def _install_urlopen(monkeypatch, status: int):
    calls: list[tuple[str, float]] = []

    def fake_urlopen(request, timeout=None):
        calls.append((request.full_url, timeout))
        return _FakeResponse(status)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


@pytest.mark.parametrize(("status", "expected_ok"), [(200, True), (503, False)])
def test_clickhouse_probe_reports_http_status(monkeypatch, status, expected_ok):
    monkeypatch.setenv("HFT_CLICKHOUSE_HOST", "ck.example")
    monkeypatch.setenv("HFT_CLICKHOUSE_HTTP_PORT", "8124")
    calls = _install_urlopen(monkeypatch, status)

    result = _health._check_clickhouse(2.5)

    assert result == {"name": "clickhouse", "ok": expected_ok, "detail": f"ck.example:8124 status={status}"}
    assert calls == [("http://ck.example:8124/?query=SELECT+1", 2.5)]


@pytest.mark.parametrize(("status", "expected_ok"), [(200, True), (500, False)])
def test_prometheus_probe_reports_http_status(monkeypatch, status, expected_ok):
    monkeypatch.setenv("HFT_PROMETHEUS_HOST", "prom.example")
    monkeypatch.setenv("HFT_PROMETHEUS_PORT", "9999")
    calls = _install_urlopen(monkeypatch, status)

    result = _health._check_prometheus(1.5)

    assert result == {"name": "prometheus", "ok": expected_ok, "detail": f"prom.example:9999 status={status}"}
    assert calls == [("http://prom.example:9999/-/healthy", 1.5)]


def test_config_valid_passes_when_settings_load(monkeypatch):
    loaded: list[bool] = []
    monkeypatch.setattr("hft_platform.config.loader.load_settings", lambda: loaded.append(True))

    assert _health._check_config_valid() == {"name": "config_valid", "ok": True, "detail": "loaded successfully"}
    assert loaded == [True]


def test_config_valid_fails_with_the_loader_error_text(monkeypatch):
    def broken():
        raise ValueError("bad yaml")

    monkeypatch.setattr("hft_platform.config.loader.load_settings", broken)

    assert _health._check_config_valid() == {"name": "config_valid", "ok": False, "detail": "bad yaml"}


def _patch_checks(monkeypatch, *, failing: str | None):
    def make(name):
        return {"name": name, "ok": name != failing, "detail": f"{name} detail"}

    monkeypatch.setattr(_health, "_check_clickhouse", lambda timeout: make("clickhouse"))
    monkeypatch.setattr(_health, "_check_checkpoint_recent", lambda: make("checkpoint_recent"))
    monkeypatch.setattr(_health, "check_wal_backlog", lambda max_files: make("wal_backlog"))
    monkeypatch.setattr(_health, "_check_prometheus", lambda timeout: make("prometheus"))
    monkeypatch.setattr(_health, "check_disk_space", lambda min_gb: make("disk_space"))
    monkeypatch.setattr(_health, "check_kill_switch", lambda: make("kill_switch"))
    monkeypatch.setattr(_health, "_check_config_valid", lambda: make("config_valid"))


_ORDER = ["clickhouse", "checkpoint_recent", "wal_backlog", "prometheus", "disk_space", "kill_switch", "config_valid"]


def test_text_report_lists_checks_in_order_and_passes(monkeypatch, capsys):
    _patch_checks(monkeypatch, failing=None)

    with pytest.raises(SystemExit) as exc:
        _health.cmd_health_preflight(Namespace(timeout=1.0, json=False))

    assert exc.value.code == 0
    expected = "".join(f"  [PASS] {name}: {name} detail\n" for name in _ORDER) + "\nOverall: PASS\n"
    assert capsys.readouterr().out == expected


def test_text_report_fails_when_any_check_fails(monkeypatch, capsys):
    _patch_checks(monkeypatch, failing="prometheus")

    with pytest.raises(SystemExit) as exc:
        _health.cmd_health_preflight(Namespace(json=False))

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "  [FAIL] prometheus: prometheus detail\n" in out
    assert out.count("[PASS]") == 6
    assert out.endswith("\nOverall: FAIL\n")
