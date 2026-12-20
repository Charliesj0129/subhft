"""Behavioural tests for SimpleMarketMaker quote generation, skew and stop-loss."""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.events import LOBStatsEvent
from hft_platform.strategies.simple_mm import SimpleMarketMaker
from hft_platform.strategy.base import StrategyContext

SYMBOL = "2330"
BID = 1_000_000
ASK = 1_000_100


def make_ctx(positions: dict[str, int]) -> StrategyContext:
    counter = itertools.count(1)

    def intent_factory(**kwargs: object) -> OrderIntent:
        return OrderIntent(
            intent_id=next(counter),
            strategy_id=str(kwargs["strategy_id"]),
            symbol=str(kwargs["symbol"]),
            intent_type=kwargs["intent_type"],
            side=kwargs["side"],
            price=kwargs["price"],
            qty=kwargs["qty"],
            tif=kwargs["tif"],
            target_order_id=kwargs["target_order_id"],
            price_type=kwargs["price_type"],
        )

    return StrategyContext(
        positions=positions,
        strategy_id="smm",
        intent_factory=intent_factory,
        price_scaler=lambda symbol, price: int(price * 10_000),
    )


def make_stats(best_bid: int = BID, best_ask: int = ASK, imbalance: float = 0.0) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=SYMBOL,
        ts=1,
        imbalance=imbalance,
        best_bid=best_bid,
        best_ask=best_ask,
        bid_depth=10,
        ask_depth=10,
    )


def run(strategy: SimpleMarketMaker, position: int, stats: LOBStatsEvent) -> list[OrderIntent]:
    return strategy.handle_event(make_ctx({SYMBOL: position}), stats)


def shape(intents: list[OrderIntent]) -> list[tuple[Side, int, int]]:
    return [(i.side, i.price, i.qty) for i in intents]


def test_flat_book_quotes_symmetric_around_micro_price_and_records_entry():
    strategy = SimpleMarketMaker("smm")
    intents = run(strategy, 0, make_stats(imbalance=0.5))
    assert shape(intents) == [(Side.BUY, 1_000_010, 1), (Side.SELL, 1_000_110, 1)]
    assert all(i.intent_type == IntentType.NEW and i.tif == TIF.LIMIT for i in intents)
    assert all(i.symbol == SYMBOL and i.strategy_id == "smm" for i in intents)
    assert strategy._last_entry_price_scaled == 1_000_110


def test_negative_imbalance_shifts_quotes_down():
    strategy = SimpleMarketMaker("smm")
    intents = run(strategy, 0, make_stats(imbalance=-0.5))
    assert shape(intents) == [(Side.BUY, 999_990, 1), (Side.SELL, 1_000_090, 1)]


def test_inventory_skew_lowers_quotes_when_long_and_keeps_entry_untouched():
    strategy = SimpleMarketMaker("smm")
    intents = run(strategy, 5, make_stats())
    assert shape(intents) == [(Side.BUY, 999_950, 1), (Side.SELL, 1_000_050, 1)]
    assert not hasattr(strategy, "_last_entry_price_scaled")


def test_inventory_skew_raises_quotes_when_short():
    intents = run(SimpleMarketMaker("smm"), -5, make_stats())
    assert shape(intents) == [(Side.BUY, 1_000_050, 1), (Side.SELL, 1_000_150, 1)]


def test_custom_skew_divisor_and_tick_ratio_change_quote_width():
    strategy = SimpleMarketMaker("smm", tick_size_ratio_pct=200, inventory_skew_divisor=1)
    intents = run(strategy, 1, make_stats())
    assert shape(intents) == [(Side.BUY, 999_650, 1), (Side.SELL, 1_000_050, 1)]


@pytest.mark.parametrize(
    ("position", "expected_sides"),
    [
        (2, [Side.SELL]),
        (-2, [Side.BUY]),
        (1, [Side.BUY, Side.SELL]),
        (-1, [Side.BUY, Side.SELL]),
    ],
)
def test_max_position_blocks_the_side_that_would_exceed_it(position, expected_sides):
    strategy = SimpleMarketMaker("smm", max_pos=2)
    intents = run(strategy, position, make_stats())
    assert [i.side for i in intents] == expected_sides
    assert all(i.qty == 1 for i in intents)


def test_position_at_zero_cap_quotes_nothing():
    strategy = SimpleMarketMaker("smm", max_pos=0)
    assert run(strategy, 0, make_stats()) == []
    assert not hasattr(strategy, "_last_entry_price_scaled")


def test_none_mid_or_spread_is_ignored_without_touching_the_book():
    strategy = SimpleMarketMaker("smm")
    strategy.ctx = make_ctx({SYMBOL: 0})
    missing_mid = SimpleNamespace(symbol=SYMBOL, mid_price_x2=None, spread_scaled=100, imbalance=0.0)
    missing_spread = SimpleNamespace(symbol=SYMBOL, mid_price_x2=2_000_100, spread_scaled=None, imbalance=0.0)
    strategy.on_stats(missing_mid)
    strategy.on_stats(missing_spread)
    assert strategy._generated_intents == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"mid_price_x2": 0},
        {"spread_scaled": 0},
        {"spread_scaled": -100},
        {"best_bid": 0},
        {"best_ask": 0},
    ],
)
def test_non_positive_prices_are_rejected(overrides):
    fields = {
        "symbol": SYMBOL,
        "mid_price_x2": 2_000_100,
        "spread_scaled": 100,
        "imbalance": 0.0,
        "best_bid": BID,
        "best_ask": ASK,
    }
    fields.update(overrides)
    strategy = SimpleMarketMaker("smm")
    strategy.ctx = make_ctx({SYMBOL: 0})
    strategy.on_stats(SimpleNamespace(**fields))
    assert strategy._generated_intents == []


def test_stop_loss_closes_long_with_a_sell_of_the_whole_position():
    strategy = SimpleMarketMaker("smm", stop_loss_scaled=100)
    strategy._last_entry_price_scaled = 1_000_100
    intents = run(strategy, 3, make_stats())
    assert shape(intents) == [(Side.SELL, 999_970, 3)]
    assert intents[0].intent_type == IntentType.NEW


def test_stop_loss_closes_short_with_a_buy_of_the_whole_position():
    strategy = SimpleMarketMaker("smm", stop_loss_scaled=100)
    strategy._last_entry_price_scaled = 1_000_000
    intents = run(strategy, -3, make_stats())
    assert shape(intents) == [(Side.BUY, 1_000_130, 3)]


def test_stop_loss_not_breached_keeps_quoting_both_sides():
    strategy = SimpleMarketMaker("smm", stop_loss_scaled=100_000)
    strategy._last_entry_price_scaled = 1_000_100
    intents = run(strategy, 3, make_stats())
    assert [i.side for i in intents] == [Side.BUY, Side.SELL]
    assert all(i.qty == 1 for i in intents)


def test_stop_loss_without_recorded_entry_uses_mid_and_never_triggers():
    strategy = SimpleMarketMaker("smm", stop_loss_scaled=1)
    intents = run(strategy, 3, make_stats())
    assert [i.side for i in intents] == [Side.BUY, Side.SELL]
    assert all(i.qty == 1 for i in intents)


def test_stop_loss_ignored_when_flat():
    strategy = SimpleMarketMaker("smm", stop_loss_scaled=1)
    strategy._last_entry_price_scaled = 0
    intents = run(strategy, 0, make_stats())
    assert [i.side for i in intents] == [Side.BUY, Side.SELL]
