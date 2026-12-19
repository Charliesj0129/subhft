"""Residual coverage for hft_platform.backtest.equity."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.backtest.equity import (
    EquitySeries,
    _build_series,
    _coerce_1d_array,
    _extract_from_named_fields,
    _extract_from_stats,
    _read_value,
    classify_equity_source,
    extract_equity_series,
    mark_to_market_equity,
)

_MOVING = [1_000_000.0, 1_000_050.0, 999_990.0]
_FLAT = [1_000_000.0, 1_000_000.0, 1_000_000.0]


@pytest.mark.parametrize(
    ("equity", "n_fills", "is_synthetic", "expected"),
    [
        (_MOVING, 4, True, "synthetic"),
        (_FLAT, 0, True, "synthetic"),
        (None, 0, False, "synthetic"),
        ([], 0, False, "synthetic"),
        (np.array([], dtype=np.float64), None, False, "synthetic"),
        (_MOVING, None, False, "real"),
        (_MOVING, 0, False, "real"),
        (_MOVING, 7, False, "real"),
        (_FLAT, 0, False, "real_no_trade"),
        (_FLAT, np.int64(0), False, "real_no_trade"),
        (_FLAT, 3, False, "real"),
        (_FLAT, None, False, "real"),
        ([5.0], 0, False, "real_no_trade"),
        ([5.0], None, False, "real"),
        (np.array(_FLAT), 0, False, "real_no_trade"),
        ((1.0, 1.0, 1.5), 0, False, "real"),
    ],
    ids=[
        "synthetic_flag_beats_motion",
        "synthetic_flag_beats_flat",
        "none_series",
        "empty_list",
        "empty_array",
        "motion_unknown_fills",
        "motion_zero_fills_still_real",
        "motion_with_fills",
        "flat_zero_fills",
        "flat_numpy_zero_fills",
        "flat_with_fills",
        "flat_unknown_fills",
        "single_sample_zero_fills",
        "single_sample_unknown_fills",
        "array_input_flat_zero_fills",
        "tuple_input_with_motion",
    ],
)
def test_classify_equity_source(equity, n_fills, is_synthetic, expected):
    assert classify_equity_source(equity, n_fills=n_fills, is_synthetic=is_synthetic) == expected


def test_mark_to_market_equity_adds_position_value_to_cash():
    result = mark_to_market_equity([100.0, 200.0], [2, -1], [10.5, 3.0])

    assert result.dtype == np.float64
    assert result.tolist() == [121.0, 197.0]


@pytest.mark.parametrize(
    ("cash", "positions", "mids"),
    [([1.0, 2.0], [1.0], [1.0, 2.0]), ([1.0], [1.0, 2.0], [1.0]), ([1.0, 2.0], [1.0, 2.0], [1.0])],
    ids=["positions_short", "cash_short", "mid_short"],
)
def test_mark_to_market_equity_rejects_shape_mismatch(cash, positions, mids):
    with pytest.raises(ValueError, match="must share the same shape"):
        mark_to_market_equity(cash, positions, mids)


def test_equity_series_validity_needs_two_samples_in_both_arrays():
    ts = np.array([1, 2], dtype=np.int64)
    eq = np.array([1.0, 2.0])

    assert EquitySeries(ts, eq).is_valid() is True
    assert EquitySeries(ts[:1], eq).is_valid() is False
    assert EquitySeries(ts, eq[:1]).is_valid() is False
    assert EquitySeries(ts, eq).equity_source == "real"


def test_series_is_read_from_the_source_object_itself_when_it_has_named_fields():
    source = SimpleNamespace(timestamps=[10, 20, 30], equity=[1.0, 2.5, 2.0])

    series = extract_equity_series(source)

    assert series is not None
    assert series.timestamps_ns.tolist() == [10, 20, 30]
    assert series.timestamps_ns.dtype == np.int64
    assert series.equity.tolist() == [1.0, 2.5, 2.0]
    assert series.equity.dtype == np.float64


def test_series_is_read_from_a_mapping_source():
    series = extract_equity_series({"timestamp": [5, 6], "equity_curve": [9.0, 8.0]})

    assert series is not None
    assert series.timestamps_ns.tolist() == [5, 6]
    assert series.equity.tolist() == [9.0, 8.0]


def test_series_falls_back_to_the_hbt_attribute_when_source_has_nothing():
    hbt = SimpleNamespace(equity_t=[1, 2, 3], equity_v=[4.0, 5.0, 6.0])

    series = extract_equity_series(SimpleNamespace(hbt=hbt))

    assert series is not None
    assert series.timestamps_ns.tolist() == [1, 2, 3]
    assert series.equity.tolist() == [4.0, 5.0, 6.0]


@pytest.mark.parametrize(
    ("ts_name", "eq_name"),
    [
        ("timestamps", "equity"),
        ("timestamp", "equity"),
        ("time", "equity"),
        ("ts", "equity"),
        ("equity_t", "equity_v"),
        ("equity_time", "equity"),
        ("timestamp", "equity_curve"),
    ],
)
def test_every_known_field_pair_is_recognised(ts_name, eq_name):
    series = _extract_from_named_fields({ts_name: [1, 2], eq_name: [3.0, 4.0]})

    assert series is not None
    assert series.timestamps_ns.tolist() == [1, 2]
    assert series.equity.tolist() == [3.0, 4.0]


def test_incomplete_pair_is_skipped_for_a_later_complete_pair():
    container = {"timestamps": [1, 2], "ts": [7, 8], "equity": None, "equity_v": [1.0, 2.0], "equity_t": [3, 4]}

    series = _extract_from_named_fields(container)

    assert series is not None
    assert series.timestamps_ns.tolist() == [3, 4]
    assert series.equity.tolist() == [1.0, 2.0]


def test_unusable_pairs_yield_nothing():
    assert _extract_from_named_fields({"timestamps": [1], "equity": [1.0]}) is None
    assert _extract_from_named_fields({"timestamps": "ab", "equity": [1.0, 2.0]}) is None
    assert _extract_from_named_fields({}) is None
    assert extract_equity_series(SimpleNamespace()) is None


def test_stats_requiring_asset_id_is_retried_with_the_asset_id():
    calls = []

    def stats(asset_id):
        calls.append(asset_id)
        return SimpleNamespace(timestamps=[1, 2], equity=[10.0, 11.0])

    series = extract_equity_series(SimpleNamespace(stats=stats), asset_id=3)

    assert calls == [3]
    assert series is not None
    assert series.equity.tolist() == [10.0, 11.0]


def test_stats_without_asset_id_is_not_retried_when_the_first_call_works():
    calls = []

    def stats(*args):
        calls.append(args)
        return {"timestamps": [1, 2], "equity": [1.0, 3.0]}

    series = _extract_from_stats(SimpleNamespace(stats=stats), 5)

    assert calls == [()]
    assert series is not None
    assert series.equity.tolist() == [1.0, 3.0]


def test_stats_that_always_raises_type_error_yields_nothing():
    calls = []

    def stats(*args):
        calls.append(args)
        raise TypeError("bad signature")

    assert _extract_from_stats(SimpleNamespace(stats=stats), 2) is None
    assert calls == [(), (2,)]


def test_stats_without_equity_in_either_call_yields_nothing():
    calls = []

    def stats(*args):
        calls.append(args)
        return SimpleNamespace(other=[1, 2])

    assert _extract_from_stats(SimpleNamespace(stats=stats), 1) is None
    assert calls == [(), (1,)]


def test_non_callable_stats_is_ignored():
    assert _extract_from_stats(SimpleNamespace(stats=[1, 2]), 0) is None
    assert _extract_from_stats(SimpleNamespace(), 0) is None


def test_stats_failure_does_not_stop_the_named_field_fallback():
    calls = []

    def stats(*args):
        calls.append(args)
        raise RuntimeError("engine closed")

    source = SimpleNamespace(stats=stats, timestamps=[1, 2], equity=[1.0, 2.0])

    assert _extract_from_stats(source, 0) is None
    assert calls == [()]

    series = extract_equity_series(source)

    assert series is not None
    assert series.equity.tolist() == [1.0, 2.0]


def test_read_value_handles_mappings_and_objects():
    assert _read_value({"a": 1}, "a") == 1
    assert _read_value({"a": 1}, "b") is None
    assert _read_value(SimpleNamespace(a=2), "a") == 2
    assert _read_value(SimpleNamespace(a=2), "b") is None


@pytest.mark.parametrize(
    ("ts", "eq"),
    [
        ([1], [1.0]),
        ([1, 2], [1.0]),
        ([1], [1.0, 2.0]),
        ([1, 2, 3], [1.0, np.nan, np.inf]),
        ([1, 2], [np.nan, np.nan]),
        (None, [1.0, 2.0]),
        ([1, 2], None),
        ("12", [1.0, 2.0]),
        ([1, 2], b"ab"),
        ([[1, 2], [3]], [1.0, 2.0]),
        ([1, 2], ["x", "y"]),
        ([[1, 2], [3, 4]], [1.0, 2.0]),
        ([], [1.0, 2.0]),
    ],
    ids=[
        "single_sample",
        "eq_shorter_leaves_one",
        "ts_shorter_leaves_one",
        "non_finite_leaves_one",
        "non_finite_leaves_none",
        "ts_none",
        "eq_none",
        "ts_string",
        "eq_bytes",
        "ragged_ts_cannot_be_array",
        "eq_not_castable_to_float",
        "two_dimensional_ts",
        "empty_ts",
    ],
)
def test_build_series_rejects_unusable_input(ts, eq):
    assert _build_series(ts, eq) is None


def test_build_series_truncates_to_common_length_and_drops_non_finite_samples():
    series = _build_series([1, 2, 3, 4], [10.0, np.nan, 30.0])

    assert series is not None
    assert series.timestamps_ns.tolist() == [1, 3]
    assert series.equity.tolist() == [10.0, 30.0]


def test_build_series_accepts_float_timestamps_by_casting():
    series = _build_series([1.0, 2.0], [3, 4])

    assert series is not None
    assert series.timestamps_ns.dtype == np.int64
    assert series.equity.dtype == np.float64
    assert series.equity.tolist() == [3.0, 4.0]


@pytest.mark.parametrize(
    "value",
    [None, "abc", b"abc", [[1, 2], [3]], [], 5, [[1, 2]], ["x"]],
    ids=["none", "str", "bytes", "ragged", "empty", "scalar", "two_dimensional", "uncastable_text"],
)
def test_coerce_1d_array_rejects(value):
    assert _coerce_1d_array(value, np.float64) is None


def test_coerce_1d_array_casts_to_requested_dtype():
    arr = _coerce_1d_array([1, 2, 3], np.float64)

    assert arr is not None
    assert arr.dtype == np.float64
    assert arr.tolist() == [1.0, 2.0, 3.0]
