"""Coverage tests for support/resistance rules: zero volume and unconfirmed breakouts."""

from __future__ import annotations

from hft_platform.reports.models import Bar5m, LargeTrade
from hft_platform.reports.rules.support_resistance import find_failed_breakouts, find_volume_at_price

PT = 10_000


def _bar(idx: int, *, open_: int, high: int, low: int, close: int, volume: int = 10) -> Bar5m:
    return Bar5m(
        ts=f"2026-03-27 09:{idx * 5:02d}:00",
        open=open_ * PT,
        high=high * PT,
        low=low * PT,
        close=close * PT,
        volume=volume,
        ticks=5,
    )


def _trade(price_pts: int, direction: str) -> LargeTrade:
    return LargeTrade(ts="2026-03-27 09:10:00", price=price_pts * PT, volume=30, direction=direction)


def _failed_high_bars() -> list[Bar5m]:
    return [
        _bar(0, open_=20_000, high=20_000, low=19_950, close=20_000),
        _bar(1, open_=20_080, high=20_100, low=19_960, close=20_090),
        _bar(2, open_=20_040, high=20_050, low=19_990, close=20_000),
    ]


def _failed_low_bars() -> list[Bar5m]:
    return [
        _bar(0, open_=20_000, high=20_050, low=19_900, close=20_000),
        _bar(1, open_=19_820, high=20_040, low=19_800, close=19_830),
        _bar(2, open_=19_900, high=20_040, low=19_850, close=19_900),
    ]


def test_volume_at_price_with_all_zero_volume_returns_nothing() -> None:
    bars = [_bar(i, open_=20_000, high=20_010, low=19_990, close=20_000, volume=0) for i in range(3)]

    assert find_volume_at_price(bars) == []


def test_volume_at_price_ignores_zero_volume_total_only() -> None:
    bars = [_bar(0, open_=20_000, high=20_010, low=19_990, close=20_000, volume=7)]

    levels = find_volume_at_price(bars)

    assert [(level.price, level.strength) for level in levels] == [(20_000 * PT, 1.0)]


def test_failed_high_breakout_needs_a_sell_trade_near_the_high() -> None:
    wrong_direction = _trade(20_100, "buy")
    too_far = _trade(20_100 + 101, "sell")

    assert find_failed_breakouts(_failed_high_bars(), [wrong_direction, too_far]) == []
    assert find_failed_breakouts(_failed_high_bars(), []) == []


def test_failed_high_breakout_is_reported_when_sell_trade_is_within_tolerance() -> None:
    levels = find_failed_breakouts(_failed_high_bars(), [_trade(20_100, "buy"), _trade(20_100 + 100, "sell")])

    assert len(levels) == 1
    assert levels[0].price == 20_100 * PT
    assert levels[0].strength == 0.8
    assert levels[0].reason.endswith("20,100")


def test_failed_low_breakout_needs_a_buy_trade_near_the_low() -> None:
    wrong_direction = _trade(19_800, "sell")
    too_far = _trade(19_800 - 101, "buy")

    assert find_failed_breakouts(_failed_low_bars(), [wrong_direction, too_far]) == []
    assert find_failed_breakouts(_failed_low_bars(), []) == []


def test_failed_low_breakout_is_reported_when_buy_trade_is_within_tolerance() -> None:
    levels = find_failed_breakouts(_failed_low_bars(), [_trade(19_800 - 100, "buy")])

    assert len(levels) == 1
    assert levels[0].price == 19_800 * PT
    assert levels[0].strength == 0.8
    assert levels[0].reason.endswith("19,800")


def test_breakout_without_enough_reversal_is_not_reported_even_with_confirming_trade() -> None:
    bars = _failed_high_bars()
    shallow = Bar5m(
        ts=bars[2].ts,
        open=bars[2].open,
        high=bars[2].high,
        low=bars[2].low,
        close=20_060 * PT,
        volume=10,
        ticks=5,
    )

    assert find_failed_breakouts([bars[0], bars[1], shallow], [_trade(20_100, "sell")]) == []
