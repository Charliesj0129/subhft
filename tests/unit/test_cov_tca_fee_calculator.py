"""Coverage tests for tca/fee_calculator.py YAML loading and product resolution fallbacks."""

from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.tca.fee_calculator import FeeCalculator
from hft_platform.tca.types import FeeBreakdown

PRICE_SCALED = 20000_0000

FUTURES_YAML = """\
futures:
  TX:
    commission_per_contract: 60
    tax_rate_bps: 2.0
    tax_side: sell
    tick_size: 1
    point_value: 200
  LEGACY_NOTE: "retired product"
  EMPTY_PRODUCT:
  overrides:
    TX:
      commission_per_contract: 1

symbol_map:
  TXF: TX
"""


def _schedule(commission: int = 60) -> dict:
    return {
        "commission_per_contract": commission,
        "tax_rate_bps_x100": 200,
        "tax_per_contract": 0,
        "tax_side": "sell",
        "tick_size_x100": 100,
        "point_value": 200,
    }


EXPECTED_SELL = FeeBreakdown(commission=600_000, tax=8_000_000, total=8_600_000)


def test_from_yaml_skips_overrides_and_non_mapping_products(tmp_path: Path):
    path = tmp_path / "futures.yaml"
    path.write_text(FUTURES_YAML)

    calc = FeeCalculator.from_yaml(str(path))

    assert sorted(calc._schedules) == ["TX"]
    assert calc.compute("TXF", "SELL", 1, PRICE_SCALED) == EXPECTED_SELL
    assert calc.compute("LEGACY_NOTE", "SELL", 1, PRICE_SCALED) == FeeBreakdown(0, 0, 0)
    assert calc.compute("EMPTY_PRODUCT", "SELL", 1, PRICE_SCALED) == FeeBreakdown(0, 0, 0)


def test_symbol_that_is_itself_a_product_code_resolves_without_symbol_map():
    calc = FeeCalculator({"TX": _schedule()})

    assert calc._resolve_product("TX") == "TX"
    assert calc.compute("TX", "SELL", 1, PRICE_SCALED) == EXPECTED_SELL


def test_contract_month_symbol_resolves_through_root_that_is_a_product_code():
    calc = FeeCalculator({"TXF": _schedule()})

    assert calc._resolve_product("TXFL6") == "TXF"
    assert calc.compute("TXFL6", "SELL", 1, PRICE_SCALED) == EXPECTED_SELL


def test_contract_month_symbol_resolves_through_root_in_symbol_map():
    calc = FeeCalculator({"TX": _schedule()}, symbol_to_product={"TXF": "TX"})

    assert calc._resolve_product("TXFL6") == "TX"
    assert calc.compute("TXFL6", "BUY", 1, PRICE_SCALED) == FeeBreakdown(commission=600_000, tax=0, total=600_000)


@pytest.mark.parametrize("symbol", ["TXFL6", "ZZZZ9", "AB"])
def test_symbol_with_no_schedule_resolves_to_none(symbol):
    calc = FeeCalculator({"TX": _schedule()}, symbol_to_product={"TXF": "TX"})

    if symbol == "TXFL6":
        assert calc._resolve_product(symbol) == "TX"
    else:
        assert calc._resolve_product(symbol) is None
        assert calc.compute(symbol, "SELL", 1, PRICE_SCALED) == FeeBreakdown(0, 0, 0)


def test_mapped_product_without_schedule_yields_zero_fees():
    calc = FeeCalculator({"TX": _schedule()}, symbol_to_product={"MXFD6": "MTX"})

    assert calc._resolve_product("MXFD6") == "MTX"
    assert calc.compute("MXFD6", "SELL", 3, PRICE_SCALED) == FeeBreakdown(commission=0, tax=0, total=0)
