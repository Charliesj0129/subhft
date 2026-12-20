"""Ring-buffer sparklines of the signal monitor's per-alpha and per-symbol state."""

from __future__ import annotations

import pytest

from hft_platform.monitor._types import AlphaState, SymbolState, WatchlistSymbol

SIZE = 20


def make_alpha() -> AlphaState:
    return AlphaState(alpha_id="qi")


def make_symbol() -> SymbolState:
    return SymbolState(symbol=WatchlistSymbol(code="TMFA6", name="tmf", product_type="future"))


RING_BUFFERS = [
    pytest.param(make_alpha, "signal_sparkline_append", "signal_sparkline_values", id="alpha-signal"),
    pytest.param(make_alpha, "zscore_sparkline_append", "zscore_sparkline_values", id="alpha-zscore"),
    pytest.param(make_symbol, "sparkline_append", "sparkline_values", id="symbol-composite"),
    pytest.param(make_symbol, "price_sparkline_append", "price_sparkline_values", id="symbol-price"),
    pytest.param(make_symbol, "vol_sparkline_append", "vol_sparkline_values", id="symbol-volume"),
    pytest.param(make_symbol, "spread_sparkline_append", "spread_sparkline_values", id="symbol-spread"),
    pytest.param(make_symbol, "imbal_sparkline_append", "imbal_sparkline_values", id="symbol-imbalance"),
]

CLEARABLE_RING_BUFFERS = [
    pytest.param(
        make_alpha, "signal_sparkline_append", "signal_sparkline_values", "signal_sparkline_clear", id="alpha"
    ),
    pytest.param(make_symbol, "sparkline_append", "sparkline_values", "sparkline_clear", id="composite"),
    pytest.param(make_symbol, "price_sparkline_append", "price_sparkline_values", "price_sparkline_clear", id="price"),
]


@pytest.mark.parametrize(("factory", "append", "values"), RING_BUFFERS)
def test_empty_ring_buffer_has_no_values(factory, append, values):
    assert getattr(factory(), values)() == []


@pytest.mark.parametrize(("factory", "append", "values"), RING_BUFFERS)
def test_partially_filled_ring_buffer_returns_values_in_insertion_order(factory, append, values):
    obj = factory()
    for value in (1.5, -2.0, 3.25):
        getattr(obj, append)(value)

    assert getattr(obj, values)() == [1.5, -2.0, 3.25]


@pytest.mark.parametrize(("factory", "append", "values"), RING_BUFFERS)
def test_exactly_full_ring_buffer_returns_all_values_oldest_first(factory, append, values):
    obj = factory()
    for i in range(SIZE):
        getattr(obj, append)(float(i))

    assert getattr(obj, values)() == [float(i) for i in range(SIZE)]


@pytest.mark.parametrize(("factory", "append", "values"), RING_BUFFERS)
def test_wrapped_ring_buffer_keeps_only_the_latest_window_oldest_first(factory, append, values):
    obj = factory()
    for i in range(SIZE + 7):
        getattr(obj, append)(float(i))

    result = getattr(obj, values)()

    assert result == [float(i) for i in range(7, SIZE + 7)]
    assert len(result) == SIZE


@pytest.mark.parametrize(("factory", "append", "values", "clear"), CLEARABLE_RING_BUFFERS)
def test_clear_empties_the_buffer_and_restarts_from_the_beginning(factory, append, values, clear):
    obj = factory()
    for i in range(SIZE + 3):
        getattr(obj, append)(float(i))

    getattr(obj, clear)()

    assert getattr(obj, values)() == []
    getattr(obj, append)(42.0)
    getattr(obj, append)(43.0)
    assert getattr(obj, values)() == [42.0, 43.0]


def test_symbol_sparkline_values_are_cached_until_the_next_append_or_clear():
    ss = make_symbol()
    ss.sparkline_append(1.0)

    first = ss.sparkline_values()
    second = ss.sparkline_values()
    assert second is first

    ss.sparkline_append(2.0)
    third = ss.sparkline_values()
    assert third == [1.0, 2.0]
    assert third is not first

    ss.sparkline_clear()
    assert ss.sparkline_values() == []


def test_symbol_buffers_are_independent_of_each_other():
    ss = make_symbol()
    ss.sparkline_append(1.0)
    ss.price_sparkline_append(2.0)
    ss.vol_sparkline_append(3.0)
    ss.spread_sparkline_append(4.0)
    ss.imbal_sparkline_append(5.0)

    assert ss.sparkline_values() == [1.0]
    assert ss.price_sparkline_values() == [2.0]
    assert ss.vol_sparkline_values() == [3.0]
    assert ss.spread_sparkline_values() == [4.0]
    assert ss.imbal_sparkline_values() == [5.0]


def test_alpha_signal_and_zscore_buffers_are_independent_of_each_other():
    alpha = make_alpha()
    alpha.signal_sparkline_append(1.0)
    alpha.zscore_sparkline_append(-1.0)
    alpha.signal_sparkline_clear()

    assert alpha.signal_sparkline_values() == []
    assert alpha.zscore_sparkline_values() == [-1.0]
