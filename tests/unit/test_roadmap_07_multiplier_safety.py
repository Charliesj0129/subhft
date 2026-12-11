"""Invalid contract point values cannot make an opening order look cheaper."""

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.validators import MaxNotionalValidator, PerSymbolNotionalValidator


@pytest.mark.parametrize("validator_type", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize("bad_value", [None, 0, -1, "invalid", RuntimeError("unavailable")])
def test_notional_validator_rejects_invalid_multiplier(validator_type, bad_value):
    validator = validator_type({"global_defaults": {"max_notional": 100_000_000}})

    def multiplier(symbol):
        if isinstance(bad_value, Exception):
            raise bad_value
        return bad_value

    validator._multiplier_fn = multiplier
    intent = OrderIntent(
        intent_id=1,
        strategy_id="strategy",
        symbol="TXF",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )
    ok, reason = validator.check(intent)
    assert not ok
    assert reason == "CONTRACT_MULTIPLIER_UNAVAILABLE"
