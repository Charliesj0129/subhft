"""Residual coverage for MakerStrategyBridge.on_session_end price telemetry."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.backtest.maker_bridge import MakerStrategyBridge
from hft_platform.contracts.strategy import TIF, IntentType, Side


def _bridge() -> MakerStrategyBridge:
    return MakerStrategyBridge(inner=SimpleNamespace(on_tick=lambda event: None), strategy_id="mk", symbol="TMFD6")


def _assert_market_force_flat(intents, *, side: Side, qty: int, price: int) -> None:
    assert len(intents) == 1
    intent = intents[0]
    assert intent.intent_type == IntentType.FORCE_FLAT
    assert intent.side == side
    assert intent.qty == qty
    assert intent.price == price
    assert intent.price_type == "MKT"
    assert intent.tif == TIF.IOC
    assert intent.symbol == "TMFD6"
    assert intent.reason == "session_end_force_flat"


def test_context_without_l1_accessor_still_flattens_with_zero_price():
    ctx = SimpleNamespace(positions={"TMFD6": -2})

    intents = _bridge().on_session_end(ctx)

    assert len(intents) == 1
    _assert_market_force_flat(intents, side=Side.BUY, qty=2, price=0)


def test_non_callable_l1_accessor_is_ignored():
    ctx = SimpleNamespace(positions={"TMFD6": 3}, get_l1_scaled="not callable")

    intents = _bridge().on_session_end(ctx)

    assert len(intents) == 1
    _assert_market_force_flat(intents, side=Side.SELL, qty=3, price=0)


@pytest.mark.parametrize(
    "malformed_l1",
    [(0, 1, 2), (0, 1, 2, None, 4, 5, 6), (0, 1, 2, "mid", 4, 5, 6)],
    ids=["too_short_index_error", "none_mid_type_error", "text_mid_value_error"],
)
def test_malformed_l1_tuple_falls_back_to_zero_price(malformed_l1):
    ctx = SimpleNamespace(positions={"TMFD6": 1}, get_l1_scaled=lambda symbol: malformed_l1)

    intents = _bridge().on_session_end(ctx)

    assert len(intents) == 1
    _assert_market_force_flat(intents, side=Side.SELL, qty=1, price=0)


def test_well_formed_l1_tuple_halves_the_doubled_mid():
    ctx = SimpleNamespace(
        positions={"TMFD6": 1},
        get_l1_scaled=lambda symbol: (0, 169_995_000, 170_005_000, 340_001_001, 10_000, 1, 1),
    )

    intents = _bridge().on_session_end(ctx)

    assert len(intents) == 1
    _assert_market_force_flat(intents, side=Side.SELL, qty=1, price=170_000_500)
