"""The real risk path must not truncate malformed contract point values."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import MaxNotionalValidator, PerSymbolNotionalValidator


@pytest.mark.parametrize("validator_type", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize("multiplier", [1.9, True, "2"])
def test_risk_engine_rejects_non_integer_contract_multiplier(tmp_path, validator_type, multiplier):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    validator = next(v for v in engine.validators if isinstance(v, validator_type))
    validator._multiplier_fn = lambda _: multiplier
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)

    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "CONTRACT_MULTIPLIER_UNAVAILABLE"
