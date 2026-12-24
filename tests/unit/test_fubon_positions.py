"""Fubon account gateway positions in the shape reconciliation and restart recovery read.

Rows are recorded-shape SDK ``Position`` stand-ins: ``symbol`` is the product code, ``buy_sell`` a pyo3
enum without ``.name``, the lots are ``orig_lots`` / ``tradable_lot``, the cost a float.  The trading symbol
comes from the autospec'd SDK's ``futopt.convert_symbol``.  Nothing connects to a broker.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.feed_adapter.fubon.account_gateway import (
    FubonAccountGateway,
    FubonBrokerPosition,
    FubonPositionError,
    translate_positions,
)
from hft_platform.feed_adapter.fubon.execution_callbacks import FubonSymbolConversionError, FubonSymbolResolver
from tests.unit.fubon_mock_helper import CallPut, fail, make_account, make_fubon_sdk_mock, ok


class _Pyo3Enum:
    """Mimics a fubon_neo enum: no .name or .value, str() is "Type.Member"."""

    __slots__ = ("_text",)

    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def _row(
    product: str = "FITX",
    side: Any = "Buy",
    lots: Any = 2,
    price: Any = 20362.0,
    tradable: Any = "same",
    expiry: Any = "202612",
    **extra: Any,
) -> SimpleNamespace:
    return SimpleNamespace(
        symbol=product,
        expiry_date=expiry,
        buy_sell=_Pyo3Enum(f"BSAction.{side}") if isinstance(side, str) else side,
        price=price,
        orig_lots=lots,
        tradable_lot=lots if tradable == "same" else tradable,
        is_spread=False,
        position_kind=1,
        **extra,
    )


@pytest.fixture()
def sdk() -> MagicMock:
    return make_fubon_sdk_mock()


@pytest.fixture()
def gateway(sdk: MagicMock) -> FubonAccountGateway:
    return FubonAccountGateway(sdk=sdk, account=make_account())


def _answer(sdk: MagicMock, rows: list[Any]) -> None:
    sdk.futopt_accounting.query_single_position.return_value = ok(rows)


def test_long_row_becomes_positive_quantity_under_the_trading_symbol(
    gateway: FubonAccountGateway, sdk: MagicMock
) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2, 20362.0)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXFL6", quantity=2, price=203_620_000)]


def test_short_row_becomes_negative_quantity(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FIMTX", "Sell", 3, 20100.5)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="MXFL6", quantity=-3, price=201_005_000)]


@pytest.mark.parametrize("buy", [_Pyo3Enum("BSAction.Buy"), "Buy", "buy", "B", "BSAction.Buy"])
def test_buy_direction_is_read_from_every_enum_spelling(buy: Any) -> None:
    resolver = FubonSymbolResolver(make_fubon_sdk_mock())

    result = translate_positions([_row(side=buy)], resolver)

    assert [p.quantity for p in result] == [2]


@pytest.mark.parametrize("sell", [_Pyo3Enum("BSAction.Sell"), "Sell", "sell", "S", "BSAction.Sell"])
def test_sell_direction_is_read_from_every_enum_spelling(sell: Any) -> None:
    resolver = FubonSymbolResolver(make_fubon_sdk_mock())

    result = translate_positions([_row(side=sell)], resolver)

    assert [p.quantity for p in result] == [-2]


def test_long_and_short_rows_of_one_symbol_net_to_one_record(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2, 20000.0), _row("FITX", "Sell", 1, 20100.0)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXFL6", quantity=1, price=200_000_000)]


def test_fully_hedged_symbol_is_a_zero_quantity_record_with_no_cost(
    gateway: FubonAccountGateway, sdk: MagicMock
) -> None:
    _answer(sdk, [_row("FITX", "Buy", 1, 20000.0), _row("FITX", "Sell", 1, 20100.0)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXFL6", quantity=0, price=0)]


def test_rows_of_one_side_sum_their_lots_and_weight_the_cost(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2, 20000.0), _row("FITX", "Buy", 1, 20300.0)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXFL6", quantity=3, price=201_000_000)]


def test_rows_of_different_symbols_stay_separate_records(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2), _row("FIMTX", "Sell", 4), _row("FITX", "Buy", 1)])

    result = gateway.get_positions()

    assert result is not None
    assert {p.code: p.quantity for p in result} == {"TXFL6": 3, "MXFL6": -4}
    assert len(result) == 2


def test_option_row_is_converted_with_its_strike_and_call_put(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("TXO", "Sell", 5, 625.0, tradable=4, strike_price=20000.0, call_put=CallPut.Call)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXO20000L6", quantity=-5, price=6_250_000)]


def test_integer_expiry_from_the_sdk_is_converted(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 1, expiry=202612)])

    result = gateway.get_positions()

    assert result is not None and [p.code for p in result] == ["TXFL6"]


def test_row_without_a_price_still_counts_its_lots_with_no_cost(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2, price=None)])

    result = gateway.get_positions()

    assert result == [FubonBrokerPosition(code="TXFL6", quantity=2, price=0)]


def test_lots_waiting_in_a_closing_order_still_count_as_held(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 5, tradable=4)])

    result = gateway.get_positions()

    assert result is not None and [p.quantity for p in result] == [5]


def test_confirmed_flat_book_is_an_empty_list_not_none(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [])

    result = gateway.get_positions()

    assert result == []
    assert result is not None


@pytest.mark.parametrize("side", ["Hold", "", None, "BSAction.FdayTrade", 1])
def test_unknown_direction_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock, side: Any) -> None:
    _answer(sdk, [_row(side=side)])

    assert gateway.get_positions() is None


def test_unknown_direction_raises_from_the_translation() -> None:
    resolver = FubonSymbolResolver(make_fubon_sdk_mock())

    with pytest.raises(FubonPositionError, match="unknown direction"):
        translate_positions([_row(side="Hold")], resolver)


@pytest.mark.parametrize("lots", [2.5, None, "two", True, -1, float("nan")])
def test_non_integer_lots_make_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock, lots: Any) -> None:
    _answer(sdk, [_row(lots=lots, tradable=None)])

    assert gateway.get_positions() is None


def test_non_integer_lots_raise_from_the_translation() -> None:
    resolver = FubonSymbolResolver(make_fubon_sdk_mock())

    with pytest.raises(FubonPositionError, match="orig_lots"):
        translate_positions([_row(lots=2.5)], resolver)


def test_tradable_lots_above_held_lots_make_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row(lots=2, tradable=3)])

    assert gateway.get_positions() is None


@pytest.mark.parametrize("price", ["20000", float("nan"), float("inf"), True])
def test_unreadable_price_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock, price: Any) -> None:
    _answer(sdk, [_row(price=price)])

    assert gateway.get_positions() is None


def test_one_unreadable_row_refuses_the_whole_book(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2), _row("FIMTX", "Hold", 1)])

    assert gateway.get_positions() is None


def test_product_the_sdk_cannot_convert_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("TMF", "Buy", 1)])

    assert gateway.get_positions() is None


def test_unconvertible_product_raises_from_the_translation() -> None:
    resolver = FubonSymbolResolver(make_fubon_sdk_mock())

    with pytest.raises(FubonSymbolConversionError, match="TMF"):
        translate_positions([_row("TMF", "Buy", 1)], resolver)


def test_row_without_an_expiry_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 1, expiry=None)])

    assert gateway.get_positions() is None


def test_two_leg_spread_row_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 1, symbol_leg2="FITX")])

    assert gateway.get_positions() is None


def test_sdk_error_result_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    sdk.futopt_accounting.query_single_position.return_value = fail("session expired")

    assert gateway.get_positions() is None


def test_sdk_exception_makes_the_book_unknown(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    sdk.futopt_accounting.query_single_position.side_effect = RuntimeError("connection lost")

    assert gateway.get_positions() is None


def test_each_contract_is_converted_once_across_queries(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 1), _row("FITX", "Sell", 1)])

    gateway.get_positions()
    gateway.get_positions()

    assert sdk.futopt.convert_symbol.call_count == 1


def test_single_position_rows_stay_raw_for_the_detail_queries(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    rows = [_row("FITX", "Buy", 2)]
    _answer(sdk, rows)

    assert gateway.get_single_positions() == rows
    assert gateway.list_position_detail() == rows


def test_translated_positions_build_the_reconciliation_broker_map(gateway: FubonAccountGateway, sdk: MagicMock) -> None:
    _answer(sdk, [_row("FITX", "Buy", 2), _row("FITX", "Sell", 1), _row("FIMTX", "Sell", 3)])

    positions = gateway.get_positions()

    assert positions is not None
    assert ReconciliationService._build_broker_map(positions) == {"TXFL6": 1, "MXFL6": -3}
