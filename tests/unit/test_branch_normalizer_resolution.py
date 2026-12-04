"""Branch gaps in ExecutionNormalizer: injected order keys, timestamp parsing, status mapping and symbol resolution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.contracts.execution import OrderStatus
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent


@pytest.fixture
def normalizer() -> ExecutionNormalizer:
    return ExecutionNormalizer(default_account_id="A1")


def test_injected_order_key_is_read_from_a_dict_payload(normalizer):
    raw = RawExecEvent(topic="deal", data={"_resolved_order_key": "S1:42"}, ingest_ts_ns=1)

    assert normalizer._resolve_order_key_from_injected(raw) == "S1:42"


@pytest.mark.parametrize(
    "data",
    [{}, {"_resolved_order_key": ""}, SimpleNamespace(_resolved_order_key="S1:42"), None],
    ids=["missing", "empty", "object_payload", "none_payload"],
)
def test_injected_order_key_is_none_without_a_usable_dict_value(normalizer, data):
    raw = RawExecEvent(topic="deal", data=data, ingest_ts_ns=1)

    assert normalizer._resolve_order_key_from_injected(raw) is None


def test_zero_padded_decimal_string_timestamp_is_read_as_seconds(normalizer):
    assert normalizer._normalize_ts_ns("0000000001700000000") == 1_700_000_000_000_000_000


def test_nanosecond_decimal_string_timestamp_is_returned_unchanged(normalizer):
    assert normalizer._normalize_ts_ns("1700000000123456789") == 1_700_000_000_123_456_789


def test_float_timestamp_already_in_nanoseconds_is_not_rescaled(normalizer):
    assert normalizer._normalize_ts_ns(1.7e18) == int(1.7e18)


@pytest.mark.parametrize(
    ("value", "nanoseconds_per_unit", "units"),
    [
        (1_700_000_000.0, 1_000_000_000, 1_700_000_000),
        (1_700_000_000_123.0, 1_000_000, 1_700_000_000_123),
        (1_700_000_000_123_456.0, 1_000, 1_700_000_000_123_456),
    ],
    ids=["seconds", "milliseconds", "microseconds"],
)
def test_float_timestamp_is_scaled_to_nanoseconds_by_magnitude(normalizer, value, nanoseconds_per_unit, units):
    assert normalizer._normalize_ts_ns(value) // nanoseconds_per_unit == units


@pytest.mark.parametrize("text", ["PartFilled", "PARTIALLY_FILLED", "part-filled"])
def test_partial_fill_statuses_map_to_partially_filled(normalizer, text):
    assert normalizer._map_status(text) == OrderStatus.PARTIALLY_FILLED


@pytest.mark.parametrize(
    ("op_type", "op_code", "expected"),
    [
        ("Cancel", "00", OrderStatus.CANCELLED),
        ("UpdatePrice", "00", OrderStatus.SUBMITTED),
        ("New", "00", OrderStatus.SUBMITTED),
        ("Cancel", "88", OrderStatus.FAILED),
        ("Deposit", "00", OrderStatus.SUBMITTED),
    ],
)
def test_order_status_without_status_text_is_derived_from_the_operation(normalizer, op_type, op_code, expected):
    assert normalizer._map_status(None, op_type=op_type, op_code=op_code) == expected


def _deal_without_symbol() -> RawExecEvent:
    return RawExecEvent(
        topic="deal",
        data={"quantity": 1, "action": "Buy", "price": 100, "seqno": "S1", "account_id": "A1", "ts": 1_700_000_000},
        ingest_ts_ns=5,
    )


def test_normalize_fill_rejects_a_deal_that_names_no_symbol(normalizer):
    raw = _deal_without_symbol()
    original_data = dict(raw.data)

    fill = normalizer.normalize_fill(raw)

    assert fill is None
    assert raw.data == original_data


def test_normalize_fill_reads_the_symbol_from_the_contract_when_the_deal_has_none(normalizer):
    raw = _deal_without_symbol()
    raw.data["contract"] = {"code": "TMFK6"}

    fill = normalizer.normalize_fill(raw)

    assert fill is not None
    assert fill.symbol == "TMFK6"
