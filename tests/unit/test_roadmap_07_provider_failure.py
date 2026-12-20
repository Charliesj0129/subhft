"""A missing position result must not be interpreted as a flat position."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


@pytest.mark.parametrize(
    "provider",
    [
        None,
        lambda *_: None,
        SimpleNamespace(),
        SimpleNamespace(positions={"p": SimpleNamespace(symbol="TXF", strategy_id="strategy", net_qty=None)}),
    ],
)
def test_risk_engine_rejects_unavailable_position_result(tmp_path, provider):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=provider)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


def test_risk_engine_allows_cancel_when_position_provider_missing(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue())
    intent = OrderIntent(1, "strategy", "TXF", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    assert engine.evaluate(intent).approved


@pytest.mark.parametrize(
    ("intent_type", "side", "reason"), [(IntentType.NEW, 2, "INVALID_SIDE"), (99, Side.BUY, "INVALID_INTENT_TYPE")]
)
def test_risk_engine_rejects_invalid_order_direction_or_type(tmp_path, intent_type, side, reason):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "strategy", "TXF", intent_type, side, 10000, 1, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == reason


@pytest.mark.parametrize("result", [0.5, True, "0"])
def test_risk_engine_rejects_non_integer_position_result(tmp_path, result):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: result)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


@pytest.mark.parametrize("qty", [0.5, True])
def test_risk_engine_rejects_non_integer_order_quantity(tmp_path, qty):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, qty, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "INVALID_QTY_TYPE"


@pytest.mark.parametrize(
    ("intent_type", "side", "price", "reason"),
    [
        (0.0, Side.BUY, 10000, "INVALID_INTENT_TYPE"),
        (IntentType.NEW, 0.0, 10000, "INVALID_SIDE"),
        (IntentType.NEW, Side.BUY, True, "FLOAT_PRICE"),
    ],
)
def test_risk_engine_rejects_ambiguous_order_field_types(tmp_path, intent_type, side, price, reason):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "strategy", "TXF", intent_type, side, price, 1, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == reason


def test_risk_engine_rejects_unidentifiable_provider_position(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    provider = SimpleNamespace(positions={"p": SimpleNamespace(net_qty=1)})
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=provider)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


@pytest.mark.parametrize("strategy", [None, "", 1])
def test_risk_engine_rejects_position_with_invalid_strategy(tmp_path, strategy):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    provider = SimpleNamespace(positions={"p": SimpleNamespace(symbol="TXF", strategy_id=strategy, net_qty=-1)})
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=provider)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 2, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"
