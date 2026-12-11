"""An opening order without a price must be rejected without throwing."""

import asyncio

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


def test_risk_rejects_missing_opening_price_without_exception(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    order = OrderIntent(1, "s", "TEST", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    order.price = None
    decision = engine.evaluate(order)
    assert not decision.approved
    assert decision.reason_code == "INVALID_PRICE_TYPE"


def test_risk_allows_cancel_with_missing_price(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    order = OrderIntent(2, "s", "TEST", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    order.price = None
    assert engine.evaluate(order).approved
