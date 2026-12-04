"""Exercise reduction decisions against an independent position oracle."""

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import RiskValidator


def _intent(side: Side, qty: int, intent_type: IntentType = IntentType.NEW) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="s",
        symbol="TEST",
        intent_type=intent_type,
        side=side,
        price=100_000,
        qty=qty,
    )


def test_reduction_matches_position_oracle() -> None:
    for position in range(-10, 11):
        validator = RiskValidator({}, position_provider=lambda symbol, strategy: position)
        for qty in range(1, 22):
            for side in (Side.BUY, Side.SELL):
                opposing = (position > 0 and side == Side.SELL) or (position < 0 and side == Side.BUY)
                expected = opposing and qty <= abs(position)
                assert validator.reduces_position(_intent(side, qty)) is expected, (position, qty, side)


@pytest.mark.parametrize("intent_type", [IntentType.CANCEL, IntentType.FORCE_FLAT])
def test_escape_intents_are_reductions_without_a_position_provider(intent_type: IntentType) -> None:
    assert RiskValidator({}).reduces_position(_intent(Side.BUY, 1, intent_type)) is True


def test_failing_position_provider_cannot_authorize_reduction() -> None:
    def broken(symbol: str, strategy: str) -> int:
        raise RuntimeError("position unavailable")

    assert RiskValidator({}, position_provider=broken).reduces_position(_intent(Side.SELL, 1)) is False


def test_position_mapping_only_counts_matching_symbol_and_strategy() -> None:
    provider = SimpleNamespace(
        positions={
            "match": SimpleNamespace(symbol="TEST", strategy_id="s", net_qty=2),
            "other_symbol": SimpleNamespace(symbol="OTHER", strategy_id="s", net_qty=-20),
            "other_strategy": SimpleNamespace(symbol="TEST", strategy_id="other", net_qty=-20),
        }
    )
    validator = RiskValidator({}, position_provider=provider)
    assert validator.reduces_position(_intent(Side.SELL, 1)) is True
    assert validator.reduces_position(_intent(Side.BUY, 1)) is False
