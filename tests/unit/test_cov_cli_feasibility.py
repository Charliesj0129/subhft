"""Coverage tests for hft_platform.cli._feasibility: the aggregated feasibility report."""

from __future__ import annotations

import datetime
import sys
import types
from argparse import Namespace
from types import SimpleNamespace

import pytest

from hft_platform.cli import _feasibility


class _FakeClient:
    instances: list[_FakeClient] = []

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        _FakeClient.instances.append(self)


_QUERIES = {
    "pnl": "query_daily_pnl",
    "slip": "query_slippage_distribution",
    "fq": "query_fill_quality",
    "lg": "query_liquidity_gate_stats",
}


@pytest.fixture()
def feasibility_env(monkeypatch):
    _FakeClient.instances = []
    rows: dict[str, list[dict]] = {key: [] for key in _QUERIES}
    seen: list[tuple[str, object, str]] = []
    driver = types.ModuleType("clickhouse_driver")
    driver.Client = _FakeClient
    monkeypatch.setitem(sys.modules, "clickhouse_driver", driver)
    for key, func_name in _QUERIES.items():

        def make(key=key):
            def query(ch, date_str):
                seen.append((key, ch, date_str))
                return rows[key]

            return query

        monkeypatch.setattr(f"hft_platform.analytics.queries.{func_name}", make())
    monkeypatch.setenv("HFT_CLICKHOUSE_HOST", "ck.example")
    monkeypatch.setenv("HFT_CLICKHOUSE_PORT", "9123")
    return SimpleNamespace(rows=rows, seen=seen)


def test_missing_clickhouse_driver_prints_install_hint_and_exits_one(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "clickhouse_driver", None)

    with pytest.raises(SystemExit) as exc:
        _feasibility.cmd_feasibility_report(Namespace(date="2026-01-02"))

    assert exc.value.code == 1
    assert capsys.readouterr().out == "clickhouse-driver not installed. Run: pip install clickhouse-driver\n"


def test_connection_failure_exits_one_before_any_query(feasibility_env, monkeypatch, capsys):
    def refuse(self, host, port):
        raise OSError("no route")

    monkeypatch.setattr(_FakeClient, "__init__", refuse)

    with pytest.raises(SystemExit) as exc:
        _feasibility.cmd_feasibility_report(Namespace(date="2026-01-02"))

    assert exc.value.code == 1
    assert capsys.readouterr().out == "Failed to connect to ClickHouse: no route\n"
    assert feasibility_env.seen == []


def test_empty_sections_print_their_placeholders(feasibility_env, capsys):
    _feasibility.cmd_feasibility_report(Namespace(date="2026-01-02"))

    out = capsys.readouterr().out
    assert out == (
        "=== Feasibility Report: 2026-01-02 ===\n\n"
        "--- Daily PnL ---\n  No fills found.\n"
        "\n--- Slippage Distribution ---\n  No slippage records found.\n"
        "\n--- Fill Quality ---\n  No fill quality data.\n"
        "\n--- Liquidity Gate ---\n  No gate events.\n"
        "\n=== End Report ===\n"
    )
    (client,) = _FakeClient.instances
    assert (client.host, client.port) == ("ck.example", 9123)
    assert [(key, ch is client, date) for key, ch, date in feasibility_env.seen] == [
        ("pnl", True, "2026-01-02"),
        ("slip", True, "2026-01-02"),
        ("fq", True, "2026-01-02"),
        ("lg", True, "2026-01-02"),
    ]


def test_populated_sections_print_one_line_per_row(feasibility_env, capsys):
    feasibility_env.rows["pnl"] = [
        {"strategy": "r47", "symbol": "TMFA6", "fill_count": 4, "total_qty": 8, "total_cost_ntd": 1234.6}
    ]
    feasibility_env.rows["slip"] = [{"symbol": "TMFA6", "count": 4, "avg_ticks": 0.55, "p95_ticks": 2.0}]
    feasibility_env.rows["fq"] = [
        {"strategy": "r47", "symbol": "TMFA6", "count": 4, "avg_latency_ms": 12.34, "p95_latency_ms": 30.0}
    ]
    feasibility_env.rows["lg"] = [
        {"symbol": "TMFA6", "passed": 3, "rejected": 1, "total": 4},
        {"symbol": "MXFA6", "passed": 0, "rejected": 0, "total": 0},
    ]

    _feasibility.cmd_feasibility_report(Namespace(date="2026-01-02"))

    out = capsys.readouterr().out
    assert f"  {'r47':20s} {'TMFA6':10s} fills=4 qty=8 cost=1235 NTD\n" in out
    assert f"  {'TMFA6':10s} n=4 avg=0.6 ticks P95=2.0 ticks\n" in out
    assert f"  {'r47':20s} {'TMFA6':10s} n=4 avg=12.3ms P95=30.0ms\n" in out
    assert f"  {'TMFA6':10s} passed=3 rejected=1 (25.0% rejected)\n" in out
    assert f"  {'MXFA6':10s} passed=0 rejected=0 (0.0% rejected)\n" in out
    assert "No fills found." not in out
    assert "No gate events." not in out


def test_date_defaults_to_today(feasibility_env, monkeypatch, capsys):
    fake_dt = SimpleNamespace(date=SimpleNamespace(today=lambda: datetime.date(2026, 5, 6)))
    monkeypatch.setattr(_feasibility, "_dt", fake_dt)

    _feasibility.cmd_feasibility_report(Namespace(date=None))

    assert capsys.readouterr().out.startswith("=== Feasibility Report: 2026-05-06 ===")
    assert {date for _, _, date in feasibility_env.seen} == {"2026-05-06"}
