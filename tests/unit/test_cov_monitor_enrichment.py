"""Validation, classification and SHM snapshot enrichment of monitor ticks."""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from hft_platform.monitor._enrichment import (
    classify_problem,
    enrich_from_snapshot,
    enrich_tick,
    validate_l1_row,
)
from hft_platform.monitor._types import RowView, Severity, SymbolState, WatchlistSymbol


def _row(**overrides) -> RowView:
    fields = {
        "symbol": "TMFC6",
        "ingest_ts": 1_000,
        "bids_price": [210_000_000],
        "asks_price": [210_500_000],
        "bids_vol": [100],
        "asks_vol": [80],
        "price_scaled": 0,
        "volume": 3,
    }
    fields.update(overrides)
    return RowView(**fields)


def _state() -> SymbolState:
    return SymbolState(symbol=WatchlistSymbol(code="TMFC6", name="TMF", product_type="future", alpha_ids=("qi",)))


def _slot(lob, ts_ns=5_000) -> SimpleNamespace:
    return SimpleNamespace(lob_fields=lob, ts_ns=ts_ns)


def test_valid_rows_pass_validation_for_lists_and_tuples():
    assert validate_l1_row(_row()) is None
    assert validate_l1_row(_row(bids_price=(1,), asks_price=(2,), bids_vol=(3,), asks_vol=(4,))) is None


@pytest.mark.parametrize(
    ("field", "bad", "reason"),
    [
        ("bids_price", None, "bids_price_not_array"),
        ("bids_price", "12", "bids_price_not_array"),
        ("bids_price", [], "bids_price_empty"),
        ("asks_price", None, "asks_price_not_array"),
        ("asks_price", 7, "asks_price_not_array"),
        ("asks_price", (), "asks_price_empty"),
        ("bids_vol", None, "bids_vol_not_array"),
        ("bids_vol", {1: 2}, "bids_vol_not_array"),
        ("bids_vol", [], "bids_vol_empty"),
        ("asks_vol", None, "asks_vol_not_array"),
        ("asks_vol", 1.5, "asks_vol_not_array"),
        ("asks_vol", [], "asks_vol_empty"),
    ],
)
def test_validate_rejects_missing_or_empty_book_columns(field, bad, reason):
    assert validate_l1_row(_row(**{field: bad})) == reason


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"bids_price": [1, 2], "bids_vol": [1]}, "bid_book_mismatch"),
        ({"asks_price": [1], "asks_vol": [1, 2]}, "ask_book_mismatch"),
        ({"bids_price": [None]}, "l1_none"),
        ({"asks_price": [None]}, "l1_none"),
        ({"bids_vol": [None]}, "l1_none"),
        ({"asks_vol": [None]}, "l1_none"),
    ],
)
def test_validate_rejects_mismatched_depth_and_missing_l1(overrides, reason):
    assert validate_l1_row(_row(**overrides)) == reason


@pytest.mark.parametrize(
    ("reason", "kwargs", "expected"),
    [
        ("bid_book_mismatch", {}, Severity.CRIT),
        ("ask_book_mismatch", {}, Severity.CRIT),
        ("bids_price_not_array", {}, Severity.CRIT),
        ("asks_vol_not_array", {"is_active": True, "session_label": ""}, Severity.CRIT),
        ("l1_none", {}, Severity.WARN),
        ("bids_price_empty", {}, Severity.WARN),
        ("bid_book_mismatch", {"is_active": False}, Severity.INFO),
        ("bid_book_mismatch", {"session_label": "[CLOSED]"}, Severity.INFO),
        ("bids_price_not_array", {"session_label": "[PRE]"}, Severity.INFO),
        ("l1_none", {"is_active": False, "session_label": "[PRE]"}, Severity.INFO),
        ("l1_none", {"session_label": "[OPEN]"}, Severity.WARN),
    ],
)
def test_classify_problem(reason, kwargs, expected):
    assert classify_problem(reason, **kwargs) is expected


def test_enrich_tick_without_resting_quantity_uses_mid_for_microprice():
    state = _state()

    payload = enrich_tick(_row(bids_vol=[0], asks_vol=[0]), state)

    assert payload["microprice_x2"] == 2_100_000 + 2_105_000
    assert payload["imbalance"] == 0.0
    assert payload["bid_qty"] == 0.0 and payload["ask_qty"] == 0.0


def test_enrich_tick_microprice_weights_by_opposite_side_quantity():
    state = _state()

    payload = enrich_tick(_row(bids_vol=[100], asks_vol=[300]), state)

    expected = int((2_100_000 * 300 + 2_105_000 * 100) / 400 * 2)
    assert payload["microprice_x2"] == expected


def test_enrich_tick_zero_price_book_has_zero_spread_bps():
    state = _state()

    payload = enrich_tick(_row(bids_price=[0], asks_price=[0]), state)

    assert payload["spread_bps"] == 0.0
    assert payload["mid_price"] == 0.0
    assert payload["spread_scaled"] == 0


def test_enrich_tick_returns_the_preallocated_buffer_and_records_history():
    state = _state()

    payload = enrich_tick(_row(volume=7), state)

    assert payload is state._payload_buf
    assert state.vol_sparkline_values() == [7.0]
    assert state.price_sparkline_values() == [210.25]
    assert state.spread_sparkline_values() == [payload["spread_bps"]]
    assert state.imbal_sparkline_values() == [payload["imbalance"]]
    assert payload["local_ts"] == 1_000


_FULL_LOB = (2_100_000, 2_105_000, 4_205_000, 5_000, 900, 700, 100, 80, 4_203_000)


def test_snapshot_enrichment_maps_lob_fields_without_rescaling_prices():
    state = _state()

    payload = enrich_from_snapshot(_slot(_FULL_LOB, ts_ns=5_000), state)

    assert payload is state._payload_buf
    assert payload["bid_px"] == 210.0
    assert payload["ask_px"] == 210.5
    assert payload["mid_price"] == 210.25
    assert payload["spread_scaled"] == 5_000
    assert payload["microprice_x2"] == 4_203_000
    assert payload["bid_qty"] == 100.0 and payload["ask_qty"] == 80.0
    assert math.isclose(payload["spread_bps"], 0.5 / 210.25 * 10_000)
    assert math.isclose(payload["imbalance"], 20 / 180)
    assert payload["ofi_l1_raw"] == 0.0
    assert payload["ofi_l1_cum"] == 0.0
    assert payload["local_ts"] == 5_000


def test_snapshot_enrichment_updates_symbol_state_and_sparklines():
    state = _state()

    payload = enrich_from_snapshot(_slot(_FULL_LOB, ts_ns=5_000), state)

    assert state.tick_count == 1
    assert state.last_update_ns == 5_000
    assert state.cursor_ts_ns == 5_000
    assert state.last_price == 210.25
    assert state.spread_bps == payload["spread_bps"]
    assert (state.bid_qty, state.ask_qty) == (100.0, 80.0)
    assert (state.prev_bid_qty, state.prev_ask_qty) == (100.0, 80.0)
    assert state.price_sparkline_values() == [210.25]
    assert state.spread_sparkline_values() == [payload["spread_bps"]]
    assert state.imbal_sparkline_values() == [payload["imbalance"]]
    assert state.vol_sparkline_values() == [0.0]


def test_snapshot_enrichment_accumulates_order_flow_imbalance_after_first_tick():
    state = _state()
    enrich_from_snapshot(_slot(_FULL_LOB, ts_ns=5_000), state)
    second = _FULL_LOB[:6] + (130, 70) + _FULL_LOB[8:]
    third = _FULL_LOB[:6] + (120, 90) + _FULL_LOB[8:]

    p2 = enrich_from_snapshot(_slot(second, ts_ns=6_000), state)
    assert p2["ofi_l1_raw"] == (130 - 100) - (70 - 80)
    assert p2["ofi_l1_cum"] == 40.0

    p3 = enrich_from_snapshot(_slot(third, ts_ns=4_000), state)
    assert p3["ofi_l1_raw"] == (120 - 130) - (90 - 70)
    assert p3["ofi_l1_cum"] == 10.0
    assert state.tick_count == 3
    assert state.last_update_ns == 4_000
    assert state.cursor_ts_ns == 6_000


@pytest.mark.parametrize(
    ("lob", "expected"),
    [
        ((), {"bid_px": 0.0, "ask_px": 0.0, "spread_scaled": 0, "bid_qty": 0.0, "ask_qty": 0.0, "microprice_x2": 0}),
        (
            (2_100_000, 2_105_000),
            {"bid_px": 210.0, "ask_px": 210.5, "spread_scaled": 0, "bid_qty": 0.0, "ask_qty": 0.0, "microprice_x2": 0},
        ),
        (
            _FULL_LOB[:4],
            {
                "bid_px": 210.0,
                "ask_px": 210.5,
                "spread_scaled": 5_000,
                "bid_qty": 0.0,
                "ask_qty": 0.0,
                "microprice_x2": 0,
            },
        ),
        (
            _FULL_LOB[:7],
            {
                "bid_px": 210.0,
                "ask_px": 210.5,
                "spread_scaled": 5_000,
                "bid_qty": 100.0,
                "ask_qty": 0.0,
                "microprice_x2": 0,
            },
        ),
        (
            _FULL_LOB[:8],
            {
                "bid_px": 210.0,
                "ask_px": 210.5,
                "spread_scaled": 5_000,
                "bid_qty": 100.0,
                "ask_qty": 80.0,
                "microprice_x2": 0,
            },
        ),
    ],
)
def test_snapshot_enrichment_defaults_fields_missing_from_short_lob(lob, expected):
    state = _state()

    payload = enrich_from_snapshot(_slot(lob), state)

    for key, value in expected.items():
        assert payload[key] == value


def test_snapshot_enrichment_zero_book_has_zero_spread_and_imbalance():
    state = _state()

    payload = enrich_from_snapshot(_slot(()), state)

    assert payload["mid_price"] == 0.0
    assert payload["spread_bps"] == 0.0
    assert payload["imbalance"] == 0.0
