"""Recovered positions must participate in real risk decisions."""

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.execution.positions import PositionStore
from hft_platform.risk.engine import RiskEngine


def make_engine(tmp_path, positions):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    return RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=positions)


def make_intent(side=Side.BUY, intent_type=IntentType.NEW):
    return OrderIntent(1, "strategy", "TXF", intent_type, side, 10000, 1, TIF.LIMIT)


@pytest.mark.parametrize("net,side", [(1, Side.BUY), (-1, Side.SELL)])
def test_recovered_position_blocks_increasing_order(tmp_path, net, side):
    positions = PositionStore()
    positions.load_recovery("local", "TXF", net, 10000, strategy_id="strategy")
    decision = make_engine(tmp_path, positions).evaluate(make_intent(side))
    assert not decision.approved
    assert decision.reason_code.startswith("POSITION_LIMIT_EXCEEDED")


def test_recovered_position_allows_reducing_order(tmp_path):
    positions = PositionStore()
    positions.load_recovery("local", "TXF", 1, 10000, strategy_id="strategy")
    assert make_engine(tmp_path, positions).evaluate(make_intent(Side.SELL)).approved


def test_unattributed_recovery_rejects_new_order_but_allows_cancel(tmp_path):
    positions = PositionStore()
    positions.load_recovery("local", "TXF", 1, 10000)
    engine = make_engine(tmp_path, positions)
    decision = engine.evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"
    assert engine.evaluate(make_intent(intent_type=IntentType.CANCEL)).approved


def test_position_lock_contention_rejects_new_order(tmp_path):
    positions = PositionStore()
    engine = make_engine(tmp_path, positions)
    with positions._fill_lock:
        decision = engine.evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


def test_recovery_with_missing_symbol_fails_closed(tmp_path):
    positions = PositionStore()
    positions._recovery_positions["damaged"] = {"strategy_id": "strategy", "net_qty": 1}
    decision = make_engine(tmp_path, positions).evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


@pytest.mark.parametrize("owner", [1, True, ["strategy"]])
def test_recovery_with_invalid_strategy_fails_closed(tmp_path, owner):
    positions = PositionStore()
    positions._recovery_positions["damaged"] = {"symbol": "TXF", "strategy_id": owner, "net_qty": 1}
    decision = make_engine(tmp_path, positions).evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


@pytest.mark.parametrize(
    "position", [SimpleNamespace(net_qty=1), SimpleNamespace(symbol="TXF", strategy_id="", net_qty=1)]
)
def test_live_position_with_invalid_identity_fails_closed(tmp_path, position):
    positions = PositionStore()
    positions.positions["damaged"] = position
    decision = make_engine(tmp_path, positions).evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"


def test_missing_recovery_map_fails_closed(tmp_path):
    positions = PositionStore()
    positions._recovery_positions = None
    decision = make_engine(tmp_path, positions).evaluate(make_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"
