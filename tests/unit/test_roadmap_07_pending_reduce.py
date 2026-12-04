"""Outstanding orders can consume a position before another cover fills."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import RiskValidator


@pytest.mark.parametrize("net,side,pending", [(1, Side.SELL, (0, 1)), (-1, Side.BUY, (1, 0))])
@pytest.mark.parametrize("state", [StormGuardState.NORMAL, StormGuardState.STORM, StormGuardState.HALT])
def test_outstanding_cover_cannot_grant_another_reduce_exemption(tmp_path, net, side, pending, state):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n  max_notional: 1\n")
    engine = RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: net,
        pending_provider=lambda *_: pending,
    )
    engine.storm_guard.state = state
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, side, 20000, 1, TIF.LIMIT)
    assert not engine.evaluate(intent).approved


@pytest.mark.parametrize("pending", [(0, 0), (1, 0)])
@pytest.mark.parametrize("state", [StormGuardState.NORMAL, StormGuardState.HALT])
def test_pending_orders_that_cannot_consume_cover_keep_exit_available(tmp_path, pending, state):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 2\n  max_notional: 1\n")
    engine = RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: 1,
        pending_provider=lambda *_: pending,
    )
    engine.storm_guard.state = state
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.SELL, 20000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved


@pytest.mark.parametrize("snapshot", [None, (True, 0), (-1, 0)])
def test_invalid_pending_snapshot_cannot_grant_reduce_exemption(tmp_path, snapshot):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n  max_notional: 1\n")
    engine = RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: 1,
        pending_provider=lambda *_: snapshot,
    )
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.SELL, 20000, 1, TIF.LIMIT)
    assert not engine.evaluate(intent).approved
    assert not engine._cmd_reduces_position(engine.create_command(intent))


def test_reduce_exemption_matches_all_prior_pending_fill_quantities():
    state = [0, 0, 0]
    validator = RiskValidator(
        {"global_defaults": {}},
        position_provider=lambda *_: state[0],
        pending_provider=lambda *_: (state[1], state[2]),
    )
    cases = 0
    for net in range(-3, 4):
        for buys in range(4):
            for sells in range(4):
                state[:] = [net, buys, sells]
                for side in (Side.BUY, Side.SELL):
                    for qty in range(1, 5):
                        intent = OrderIntent(1, "s", "TXF", IntentType.NEW, side, 20000, qty, TIF.LIMIT)
                        signed = qty if side == Side.BUY else -qty
                        expected = True
                        for filled_buys in range(buys + 1):
                            for filled_sells in range(sells + 1):
                                before = net + filled_buys - filled_sells
                                after = before + signed
                                if abs(after) >= abs(before) or before * after < 0:
                                    expected = False
                        assert validator.reduces_position(intent) is expected
                        cases += 1
    assert cases == 896
