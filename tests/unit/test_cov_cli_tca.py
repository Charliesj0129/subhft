"""Coverage tests for hft_platform.cli._tca: the daily TCA report command."""

from __future__ import annotations

import datetime
import sys
import types
from argparse import Namespace
from types import SimpleNamespace

import pytest

from hft_platform.cli import _tca


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        _FakeClient.instances.append(self)


class _FakeAnalyzer:
    reports: list = []
    built: list[dict] = []
    requested_dates: list[str] = []

    def __init__(self, ch_client, point_value_map, symbol_to_product) -> None:
        _FakeAnalyzer.built.append(
            {"ch_client": ch_client, "point_value_map": point_value_map, "symbol_to_product": symbol_to_product}
        )

    def daily_report(self, date_str: str):
        _FakeAnalyzer.requested_dates.append(date_str)
        return list(_FakeAnalyzer.reports)


@pytest.fixture()
def tca_env(monkeypatch):
    _FakeClient.instances = []
    _FakeAnalyzer.reports = []
    _FakeAnalyzer.built = []
    _FakeAnalyzer.requested_dates = []
    driver = types.ModuleType("clickhouse_driver")
    driver.Client = _FakeClient
    monkeypatch.setitem(sys.modules, "clickhouse_driver", driver)
    monkeypatch.setattr("hft_platform.tca.analyzer.TCAAnalyzer", _FakeAnalyzer)
    monkeypatch.setattr("hft_platform.tca.analyzer._default_fee_yaml_path", lambda: "fees.yaml")
    monkeypatch.setattr(
        "hft_platform.tca.analyzer.load_point_value_config",
        lambda path: ({"TMF": 10, "path": path}, {"TMFA6": "TMF"}),
    )
    monkeypatch.setenv("HFT_CLICKHOUSE_HOST", "ck.example")
    monkeypatch.setenv("HFT_CLICKHOUSE_PORT", "9123")
    return SimpleNamespace(client=_FakeClient, analyzer=_FakeAnalyzer)


def _report(strategy: str, symbol: str, trades: int, volume: int, comm: float, tax: float, total: float):
    return SimpleNamespace(
        strategy=strategy,
        symbol=symbol,
        trade_count=trades,
        volume=volume,
        commission_bps_mean=comm,
        tax_bps_mean=tax,
        total_cost_bps_mean=total,
    )


def test_missing_clickhouse_driver_prints_install_hint_and_exits_one(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "clickhouse_driver", None)

    with pytest.raises(SystemExit) as exc:
        _tca.cmd_tca_daily(Namespace(date="2026-01-02"))

    assert exc.value.code == 1
    assert capsys.readouterr().out == "clickhouse-driver not installed. Run: pip install clickhouse-driver\n"


def test_connection_failure_names_the_endpoint_and_exits_one(tca_env, monkeypatch, capsys):
    def refuse(self, host, port):
        raise ConnectionError("refused")

    monkeypatch.setattr(tca_env.client, "__init__", refuse)

    with pytest.raises(SystemExit) as exc:
        _tca.cmd_tca_daily(Namespace(date="2026-01-02"))

    assert exc.value.code == 1
    assert capsys.readouterr().out == "Failed to connect to ClickHouse at ck.example:9123: refused\n"
    assert tca_env.analyzer.built == []


def test_no_fills_prints_a_notice_and_no_table(tca_env, capsys):
    _tca.cmd_tca_daily(Namespace(date="2026-01-02"))

    assert capsys.readouterr().out == "No fills found for 2026-01-02.\n"
    assert tca_env.analyzer.requested_dates == ["2026-01-02"]
    (client,) = tca_env.client.instances
    assert (client.host, client.port) == ("ck.example", 9123)
    (built,) = tca_env.analyzer.built
    assert built["ch_client"] is client
    assert built["point_value_map"] == {"TMF": 10, "path": "fees.yaml"}
    assert built["symbol_to_product"] == {"TMFA6": "TMF"}


def test_report_prints_one_formatted_row_per_group(tca_env, capsys):
    tca_env.analyzer.reports = [
        _report("r47", "TMFA6", 12, 30, 1.234, 0.5, 1.734),
        _report("mm", "MXFA6", 3, 4, 10.0, 2.25, 12.25),
    ]

    _tca.cmd_tca_daily(Namespace(date="2026-01-02"))

    lines = capsys.readouterr().out.split("\n")
    header = "Strategy             Symbol      Trades   Volume   Comm bps   Tax bps  Total bps"
    assert lines[0] == ""
    assert lines[1] == "TCA Daily Report — 2026-01-02"
    assert lines[2] == "=" * len(header)
    assert lines[3] == header
    assert lines[4] == "-" * len(header)
    assert lines[5] == f"{'r47':<20} {'TMFA6':<10} {12:>7} {30:>8} {1.234:>10.2f} {0.5:>9.2f} {1.734:>10.2f}"
    assert lines[6] == f"{'mm':<20} {'MXFA6':<10} {3:>7} {4:>8} {10.0:>10.2f} {2.25:>9.2f} {12.25:>10.2f}"
    assert lines[7] == "-" * len(header)
    assert lines[8] == "Total groups: 2"


def test_date_defaults_to_today(tca_env, monkeypatch, capsys):
    fake_dt = SimpleNamespace(date=SimpleNamespace(today=lambda: datetime.date(2026, 3, 4)))
    monkeypatch.setattr(_tca, "_dt", fake_dt)

    _tca.cmd_tca_daily(Namespace(date=None))

    assert tca_env.analyzer.requested_dates == ["2026-03-04"]
    assert "No fills found for 2026-03-04." in capsys.readouterr().out
