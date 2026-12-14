"""A reload caller must not retain write access to the active risk limits."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


def test_reload_external_mutation_does_not_change_position_limit(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    supplied = {"global_defaults": {"max_position_lots": 1}, "strategies": {"s": {"max_position_lots": 1}}}
    engine.on_config_reload(supplied)
    supplied["strategies"]["s"]["max_position_lots"] = 2
    order = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 2, TIF.LIMIT)
    assert engine.evaluate(order).reason_code.startswith("POSITION_LIMIT_EXCEEDED")


def test_reload_snapshot_failure_blocks_opening_but_allows_cancel(tmp_path):
    class BadCopy:
        def __deepcopy__(self, memo):
            raise ValueError("snapshot unavailable")

    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    with pytest.raises(ValueError, match="snapshot unavailable"):
        engine.on_config_reload({"global_defaults": {}, "extra": BadCopy()})
    order = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    cancel = OrderIntent(2, "s", "TXF", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    assert engine.evaluate(order).reason_code == "RISK_CONFIG_RELOAD_FAILED"
    assert engine.evaluate(cancel).approved
