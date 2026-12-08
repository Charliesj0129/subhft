"""Fubon open-order listing: status mapping, normalisation and fail-closed behaviour.

Rows are recorded-shape fakes of the SDK's ``FutOptOrderResult`` (field names from the fubon-neo 2.5.0
docstrings; the side is a pyo3-like enum with no ``.name``).  The SDK is the autospec'd stand-in from
fubon_mock_helper, so a wrong call fails; nothing here connects to a broker.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import warnings
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests.unit.fubon_mock_helper import (
    FutOptMarketType,
    fail,
    install_fubon_neo_mock,
    make_account,
    make_fubon_sdk_mock,
    ok,
)

install_fubon_neo_mock()

from hft_platform.feed_adapter.fubon.client import FubonClient
from hft_platform.feed_adapter.fubon.facade import FubonClientFacade
from hft_platform.feed_adapter.fubon.open_orders import (
    OPEN_ORDER_MARKETS,
    OrderState,
    classify_order_status,
    exchange_ts_ns,
    normalize_order_result,
)
from hft_platform.feed_adapter.fubon.order_codec import FubonSdkResultError
from hft_platform.feed_adapter.fubon.order_gateway import FubonOrderGateway
from hft_platform.order.adapter import OrderAdapter


class _Pyo3Enum:
    """Mimics fubon_neo enums: no .name, str() is 'Type.Member'."""

    __slots__ = ("_text",)

    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def make_row(**over: Any) -> SimpleNamespace:
    """A recorded-shape FutOptOrderResult: one working 3-lot buy limit order on TXFL6."""
    fields: dict[str, Any] = {
        "function_type": 10,
        "date": "2026/12/08",
        "seq_no": "00110212663",
        "branch_no": "6460",
        "account": "1234567",
        "order_no": "l0001",
        "asset_type": 1,
        "market_type": _Pyo3Enum("FutOptMarketType.Future"),
        "buy_sell": _Pyo3Enum("BSAction.Buy"),
        "symbol": "FITX",
        "expiry_date": "202612",
        "strike_price": None,
        "call_put": None,
        "lot": 3,
        "time_in_force": _Pyo3Enum("TimeInForce.ROD"),
        "order_type": _Pyo3Enum("FutOptOrderType.New"),
        "is_pre_order": False,
        "status": 10,
        "after_price_type": _Pyo3Enum("FutOptPriceType.Limit"),
        "after_price": 19900.0,
        "after_lot": 3,
        "filled_lot": 0,
        "filled_money": 0,
        "before_lot": 0,
        "before_price": 0.0,
        "user_def": "A1B2C3",
        "last_time": "13:39:05",
        "error_message": None,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


def serve(sdk: MagicMock, **by_market: list[Any]) -> None:
    """Make get_order_results answer each market with its rows (none for a market not named)."""

    def answer(account: Any, market_type: Any = None) -> Any:
        return ok(list(by_market.get(market_type.name, [])))

    sdk.futopt.get_order_results.side_effect = answer


@pytest.fixture()
def sdk() -> MagicMock:
    return make_fubon_sdk_mock()


@pytest.fixture()
def gw(sdk: MagicMock) -> FubonOrderGateway:
    return FubonOrderGateway(sdk, account=make_account())


def test_working_order_listed_open_with_normalised_fields(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(after_price=41.25)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.OPEN
    assert record.order_no == "l0001"
    assert record.order_id == "l0001"
    assert record.seq_no == "00110212663"
    assert record.user_def == "A1B2C3"
    assert record.price == 412_500
    assert isinstance(record.price, int)
    assert record.qty == 3
    assert record.filled_qty == 0
    assert record.side == "Buy"
    assert record.product == "FITX"
    assert record.expiry_date == "202612"
    assert record.market_type == "Future"
    assert record.status_code == 10
    assert record.partially_filled is False


@pytest.mark.parametrize("status", [0, 4, 10])
def test_open_status_codes_are_listed_as_open(sdk: MagicMock, gw: FubonOrderGateway, status: int) -> None:
    serve(sdk, Future=[make_row(status=status)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.OPEN
    assert record.status_code == status


def test_partially_filled_working_order_stays_open(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status=10, lot=3, after_lot=3, filled_lot=1)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.OPEN
    assert record.partially_filled is True
    assert record.filled_qty == 1
    assert record.qty == 3


def test_filled_order_is_closed_and_not_listed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    filled = make_row(status=50, filled_lot=3)
    serve(sdk, Future=[filled])

    assert gw.list_open_orders() == []
    (record,) = gw.list_orders()
    assert record.state is OrderState.CLOSED
    assert record.filled_qty == 3


def test_cancelled_order_is_closed_and_not_listed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status=30, function_type=30)])

    assert gw.list_open_orders() == []
    assert [r.state for r in gw.list_orders()] == [OrderState.CLOSED]


def test_cancelled_after_partial_fill_is_closed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status=40, filled_lot=1)])

    assert gw.list_open_orders() == []
    assert [r.state for r in gw.list_orders()] == [OrderState.CLOSED]


def test_rejected_order_is_closed_and_not_listed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status=90, error_message="price out of range")])

    assert gw.list_open_orders() == []
    assert [r.state for r in gw.list_orders()] == [OrderState.CLOSED]


@pytest.mark.parametrize("status", [7, 9, 15, 20, 99, -1, None, "", "abc", 10.5, True, 1_000_000])
def test_unknown_status_counts_as_open(sdk: MagicMock, gw: FubonOrderGateway, status: Any) -> None:
    serve(sdk, Future=[make_row(status=status)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.UNKNOWN
    assert record.order_no == "l0001"


@pytest.mark.parametrize(
    ("status", "filled_lot"),
    [(50, 0), (50, None), (40, 0), (40, None), (90, 1), (50, "x")],
)
def test_closed_status_without_fill_evidence_counts_as_open(
    sdk: MagicMock, gw: FubonOrderGateway, status: int, filled_lot: Any
) -> None:
    serve(sdk, Future=[make_row(status=status, filled_lot=filled_lot)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.UNKNOWN


def test_numeric_string_status_is_read_as_its_code(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status="10"), make_row(order_no="l0002", seq_no="2", status="30")])

    states = {record.order_no: record.state for record in gw.list_orders()}

    assert states == {"l0001": OrderState.OPEN, "l0002": OrderState.CLOSED}


def test_mixed_book_lists_only_orders_not_proven_closed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(
        sdk,
        Future=[
            make_row(order_no="a", seq_no="1", status=50, filled_lot=3),
            make_row(order_no="b", seq_no="2", status=10),
            make_row(order_no="c", seq_no="3", status=30),
            make_row(order_no="d", seq_no="4", status=77),
        ],
    )

    assert sorted(r.order_no for r in gw.list_open_orders()) == ["b", "d"]


def test_empty_result_lists_no_orders_and_queries_every_market(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk)

    assert gw.list_open_orders() == []

    asked = [call.args[1] for call in sdk.futopt.get_order_results.call_args_list]
    assert asked == [
        FutOptMarketType.Future,
        FutOptMarketType.FutureNight,
        FutOptMarketType.Option,
        FutOptMarketType.OptionNight,
    ]
    assert tuple(m.name for m in asked) == OPEN_ORDER_MARKETS


def test_working_order_in_night_session_market_is_listed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, FutureNight=[make_row(market_type=None)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.OPEN
    assert record.market_type == "FutureNight"


def test_failed_sdk_envelope_raises_instead_of_reading_as_empty(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    sdk.futopt.get_order_results.return_value = fail("account not allowed")

    with pytest.raises(FubonSdkResultError, match="get_order_results"):
        gw.list_open_orders()


def test_sdk_exception_propagates_as_listing_failure(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    sdk.futopt.get_order_results.side_effect = ConnectionError("socket closed")

    with pytest.raises(ConnectionError):
        gw.list_open_orders()


def test_one_market_failing_fails_the_whole_listing(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    def answer(account: Any, market_type: Any = None) -> Any:
        return fail("no options permission") if market_type is FutOptMarketType.Option else ok([])

    sdk.futopt.get_order_results.side_effect = answer

    with pytest.raises(FubonSdkResultError):
        gw.list_open_orders()


@pytest.mark.parametrize("data", [None, "rows", {"a": 1}, 3])
def test_non_list_data_raises_instead_of_reading_as_empty(sdk: MagicMock, gw: FubonOrderGateway, data: Any) -> None:
    sdk.futopt.get_order_results.return_value = ok(data)

    with pytest.raises(FubonSdkResultError, match="expected a list"):
        gw.list_open_orders()


def test_no_sdk_or_no_account_raises_instead_of_listing(sdk: MagicMock) -> None:
    with pytest.raises(NotImplementedError):
        FubonOrderGateway(None, account=make_account()).list_open_orders()
    with pytest.raises(RuntimeError, match="no trading account"):
        FubonOrderGateway(sdk).list_open_orders()
    sdk.futopt.get_order_results.assert_not_called()


def test_unknown_market_name_is_refused(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    with pytest.raises(ValueError, match="Unknown futopt market type"):
        gw.list_orders(["Stock"])


def test_markets_argument_limits_the_queries(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Option=[make_row(market_type=None)])

    records = gw.list_orders(["Option"])

    assert [call.args[1] for call in sdk.futopt.get_order_results.call_args_list] == [FutOptMarketType.Option]
    assert [r.market_type for r in records] == ["Option"]


def test_same_order_answered_by_two_markets_is_listed_once(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row()], FutureNight=[make_row()])

    assert len(gw.list_open_orders()) == 1


def test_disagreeing_answers_for_one_order_keep_the_one_not_closed(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(status=30)], FutureNight=[make_row(status=10)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.OPEN


def test_row_without_any_order_identity_is_listed_as_unknown(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[make_row(order_no=None, seq_no=None, status=None)])

    (record,) = gw.list_open_orders()

    assert record.state is OrderState.UNKNOWN
    assert record.order_no == ""
    assert record.seq_no == ""


def test_row_given_as_dict_is_normalised(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    serve(sdk, Future=[{"order_no": "d1", "seq_no": "9", "status": 10, "lot": 2, "filled_lot": 0, "after_price": 100}])

    (record,) = gw.list_open_orders()

    assert (record.order_no, record.qty, record.price, record.state) == ("d1", 2, 1_000_000, OrderState.OPEN)


@pytest.mark.parametrize(
    ("raw", "scaled"),
    [(19900.0, 199_000_000), (19900, 199_000_000), ("41.25", 412_500), (0.5, 5_000), (None, 0), (float("nan"), 0)],
)
def test_price_is_normalised_to_scaled_int(raw: Any, scaled: int) -> None:
    record = normalize_order_result(make_row(after_price=raw, price=None))

    assert record.price == scaled
    assert isinstance(record.price, int)


def test_price_falls_back_to_the_order_price_when_no_after_price() -> None:
    record = normalize_order_result(make_row(after_price=None, price=20000.5))

    assert record.price == 200_005_000


def test_quantity_prefers_after_lot_then_lot_and_is_int() -> None:
    assert normalize_order_result(make_row(lot=3, after_lot=2)).qty == 2
    assert normalize_order_result(make_row(lot=3, after_lot=0)).qty == 3
    assert normalize_order_result(make_row(lot=3, after_lot=None)).qty == 3
    assert normalize_order_result(make_row(lot=None, after_lot=None)).qty == 0
    assert type(normalize_order_result(make_row(lot="4", after_lot=None)).qty) is int


def test_side_from_pyo3_enum_without_name_maps_to_buy_and_sell() -> None:
    assert normalize_order_result(make_row(buy_sell=_Pyo3Enum("BSAction.Buy"))).side == "Buy"
    assert normalize_order_result(make_row(buy_sell=_Pyo3Enum("BSAction.Sell"))).side == "Sell"
    assert normalize_order_result(make_row(buy_sell=None)).side == ""


def test_exchange_timestamp_keeps_taipei_wall_clock_as_utc_epoch_ns() -> None:
    expected = int(dt.datetime(2026, 12, 8, 5, 39, 5, tzinfo=dt.timezone.utc).timestamp()) * 1_000_000_000

    record = normalize_order_result(make_row(date="2026/12/08", last_time="13:39:05"))

    assert record.exch_ts_ns == expected
    assert record.exch_time == "2026/12/08 13:39:05"


def test_exchange_timestamp_crosses_the_taipei_midnight_into_the_previous_utc_day() -> None:
    expected = int(dt.datetime(2026, 12, 7, 16, 30, 0, tzinfo=dt.timezone.utc).timestamp()) * 1_000_000_000

    assert exchange_ts_ns("2026/12/08", "00:30:00") == expected


@pytest.mark.parametrize(
    ("date_text", "time_text"),
    [(None, "13:39:05"), ("", "13:39:05"), ("2026/13/08", "13:39:05"), ("2026/12/08", "25:00:00"), ("x", "y")],
)
def test_exchange_timestamp_unreadable_is_zero(date_text: Any, time_text: Any) -> None:
    assert exchange_ts_ns(date_text, time_text) == 0


def test_classify_order_status_table_is_explicit() -> None:
    assert [classify_order_status(code, 0) for code in (0, 4, 10)] == [OrderState.OPEN] * 3
    assert classify_order_status(30, 0) is OrderState.CLOSED
    assert classify_order_status(40, 1) is OrderState.CLOSED
    assert classify_order_status(50, 1) is OrderState.CLOSED
    assert classify_order_status(90, 0) is OrderState.CLOSED
    assert classify_order_status(90, None) is OrderState.CLOSED
    assert classify_order_status(50, 0) is OrderState.UNKNOWN
    assert classify_order_status(1234, 5) is OrderState.UNKNOWN


def test_cancel_of_a_listed_order_hands_the_sdk_its_own_row(sdk: MagicMock, gw: FubonOrderGateway) -> None:
    row = make_row()
    serve(sdk, Future=[row])
    sdk.futopt.cancel_order.return_value = ok(row)
    (record,) = gw.list_open_orders()

    gw.cancel_order(record)

    sdk.futopt.cancel_order.assert_called_once()
    assert sdk.futopt.cancel_order.call_args.args[1] is row


def test_cancel_of_a_listed_order_without_its_row_resolves_by_order_number(
    sdk: MagicMock, gw: FubonOrderGateway
) -> None:
    row = make_row()
    sdk.futopt.cancel_order.return_value = ok(row)
    sdk.futopt.get_order_results.return_value = ok([row])
    stripped = dataclasses.replace(normalize_order_result(row), raw=None)

    gw.cancel_order(stripped)

    assert sdk.futopt.cancel_order.call_args.args[1] is row


def test_listed_order_exposes_the_ids_and_token_the_order_adapter_reads() -> None:
    record = normalize_order_result(make_row())

    assert OrderAdapter._broker_ids_of(record) == {"l0001", "00110212663"}
    assert OrderAdapter._sdk_field(OrderAdapter._sdk_field(record, "order"), "custom_field") == "A1B2C3"


def test_facade_lists_open_orders_through_its_order_gateway(sdk: MagicMock) -> None:
    serve(sdk, Future=[make_row(), make_row(order_no="l0002", seq_no="2", status=30)])
    facade = FubonClientFacade(symbols_path=None, broker_config=None)
    facade._order_gateway = FubonOrderGateway(sdk, account=make_account())

    assert [r.order_no for r in facade.list_open_orders()] == ["l0001"]
    assert sorted(r.order_no for r in facade.list_orders()) == ["l0001", "l0002"]
    assert callable(getattr(type(facade), "list_open_orders", None))


def test_facade_without_an_sdk_session_raises_instead_of_listing_empty() -> None:
    facade = FubonClientFacade(symbols_path=None, broker_config=None)

    with pytest.raises(NotImplementedError):
        facade.list_open_orders()


def test_legacy_client_lists_open_orders_through_its_order_gateway(sdk: MagicMock) -> None:
    serve(sdk, Future=[make_row()])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        client = FubonClient()
    client._order_gateway = FubonOrderGateway(sdk, account=make_account())

    assert [r.order_no for r in client.list_open_orders()] == ["l0001"]
