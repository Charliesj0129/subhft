"""``OrderGateway.list_fill_records``: the broker's deals only, never an empty answer standing in for a failure."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade
from hft_platform.feed_adapter.shioaji.order_gateway import OrderGateway


class _SdkMapping:
    """Mapping-shaped but not a ``dict``, like the SDK's ``OrderEventDict``."""

    def __init__(self, **data: Any) -> None:
        self._data = data

    def keys(self) -> list[str]:
        return list(self._data)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


def _state(value: str) -> Any:
    return SimpleNamespace(value=value)


def _gateway(api: Any, mode: str = "real") -> OrderGateway:
    client = MagicMock()
    client.api = api
    client.mode = mode
    return OrderGateway(client)


def _api(records: Any, *, futopt: Any = "FUT", stock: Any = None) -> Any:
    listing = MagicMock(side_effect=records) if isinstance(records, Exception) else MagicMock(return_value=records)
    return SimpleNamespace(futopt_account=futopt, stock_account=stock, order_deal_records=listing)


def test_only_deals_are_returned_and_as_plain_dicts():
    api = _api(
        [
            (_state("FORDER"), _SdkMapping(operation="New")),
            (_state("FDEAL"), _SdkMapping(ordno="o1", seqno="s1")),
            (_state("SDEAL"), _SdkMapping(ordno="o2", seqno="s2")),
        ]
    )

    out = _gateway(api).list_fill_records(timeout_ms=1234)

    api.order_deal_records.assert_called_once_with("FUT", timeout=1234)
    assert out == [{"ordno": "o1", "seqno": "s1"}, {"ordno": "o2", "seqno": "s2"}]


def test_both_accounts_are_queried():
    api = _api([], stock="STK")

    assert _gateway(api).list_fill_records() == []
    assert [call.args[0] for call in api.order_deal_records.call_args_list] == ["FUT", "STK"]


def test_a_broker_failure_is_raised():
    with pytest.raises(TimeoutError):
        _gateway(_api(TimeoutError("30s"))).list_fill_records()


def test_no_account_is_raised():
    with pytest.raises(RuntimeError, match="no trading account"):
        _gateway(_api([], futopt=None)).list_fill_records()


def test_an_sdk_without_the_query_is_raised():
    with pytest.raises(RuntimeError, match="order_deal_records"):
        _gateway(SimpleNamespace(futopt_account="FUT", stock_account=None)).list_fill_records()


def test_simulation_mode_does_not_query():
    api = _api([(_state("FDEAL"), {"ordno": "o1"})])

    assert _gateway(api, mode="simulation").list_fill_records() == []
    api.order_deal_records.assert_not_called()


def test_the_facade_delegates_to_the_order_gateway():
    facade = ShioajiClientFacade.__new__(ShioajiClientFacade)
    facade.order_gateway = MagicMock()

    assert facade.list_fill_records() is facade.order_gateway.list_fill_records.return_value
