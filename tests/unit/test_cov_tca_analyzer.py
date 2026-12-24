"""Coverage tests for tca/analyzer.py default fee config path and zero-notional reports."""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.tca.analyzer import TCAAnalyzer, _default_fee_yaml_path, load_point_value_config


class FakeClickHouse:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def execute(self, query: str, params: dict | None = None) -> list[tuple]:
        return self._rows


def _row(
    notional: int | None,
    fee: int | None = 0,
    tax: int | None = 0,
    delay_mean: float | None = 0.0,
    exec_mean: float | None = 0.0,
) -> tuple:
    return ("strat_a", "TXFD6", 4, 8, notional, fee, tax, delay_mean, 1.5, exec_mean, 2.5)


def test_default_fee_yaml_path_points_at_repo_futures_fee_config():
    repo_root = Path(__file__).resolve().parents[2]

    path = _default_fee_yaml_path()

    assert Path(path).resolve() == repo_root / "config" / "base" / "fees" / "futures.yaml"
    point_values, symbol_map = load_point_value_config(path)
    assert point_values["TX"] == 200
    assert point_values["MTX"] == 50
    assert symbol_map["TXF"] == "TX"


@pytest.mark.parametrize("notional", [0, None], ids=["zero", "null"])
def test_zero_notional_reports_zero_fee_bps_even_when_fees_were_charged(notional):
    analyzer = TCAAnalyzer(FakeClickHouse([_row(notional, fee=300_0000, tax=100_0000, delay_mean=0.4, exec_mean=0.6)]))

    (report,) = analyzer.daily_report("2026-12-17")

    assert report.notional == 0
    assert report.commission_bps_mean == 0.0
    assert report.tax_bps_mean == 0.0
    assert report.delay_cost_bps_mean == pytest.approx(0.4)
    assert report.exec_cost_bps_mean == pytest.approx(0.6)
    assert report.total_cost_bps_mean == pytest.approx(1.0)
    assert report.total_cost_bps_p95 == pytest.approx(4.0)
    assert report.trade_count == 4
    assert report.volume == 8


def test_positive_notional_reports_fee_bps_against_scaled_notional():
    analyzer = TCAAnalyzer(FakeClickHouse([_row(notional=1_000_000_0000, fee=3_000_0000, tax=1_000_0000)]))

    (report,) = analyzer.daily_report("2026-12-17")

    assert report.notional == 1_000_000_0000
    assert report.tax_bps_mean == pytest.approx(10.0)
    assert report.commission_bps_mean == pytest.approx(20.0)
    assert report.total_cost_bps_mean == pytest.approx(30.0)
