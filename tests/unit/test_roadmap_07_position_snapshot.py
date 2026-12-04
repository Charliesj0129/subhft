"""Position-limit decisions must use one snapshot for the limit and bypass."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk.engine import RiskEngine


def test_position_limit_rejects_when_bypass_snapshot_changes(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    readings = iter((0, 0, 0, -2))

    def position(*_):
        return next(readings, -2)

    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=position)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 2, TIF.LIMIT)

    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code.startswith("POSITION_LIMIT_EXCEEDED")


@pytest.mark.parametrize("net,side", [(-5, Side.BUY), (5, Side.SELL)])
def test_position_limit_rejects_over_limit_order_that_crosses_flat(tmp_path, net, side):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: net)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, side, 10000, 9, TIF.LIMIT)

    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code.startswith("POSITION_LIMIT_EXCEEDED")


@pytest.mark.parametrize("net,side,qty", [(-5, Side.BUY, 1), (5, Side.SELL, 1), (-5, Side.BUY, 6)])
def test_position_limit_allows_cover_and_crossing_within_limit(tmp_path, net, side, qty):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: net)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, side, 10000, qty, TIF.LIMIT)

    assert engine.evaluate(intent).approved


@pytest.mark.parametrize("net,side", [(-5, Side.BUY), (5, Side.SELL)])
def test_cross_flat_order_does_not_bypass_notional_limit(tmp_path, net, side):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n  max_notional: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: net)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, side, 10000, 6, TIF.LIMIT)

    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code.startswith("MAX_NOTIONAL_EXCEEDED")


def test_halt_command_does_not_classify_cross_flat_as_cover(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: -5)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 6, TIF.LIMIT)

    assert not engine._cmd_reduces_position(engine.create_command(intent))


@pytest.mark.parametrize("error", [RuntimeError, KeyError])
def test_halt_command_position_provider_failure_is_not_a_cover(tmp_path, error):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")

    def unavailable(*_):
        raise error("position snapshot unavailable")

    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=unavailable)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)

    assert not engine._cmd_reduces_position(engine.create_command(intent))


def test_fast_gate_does_not_exempt_cross_flat_order(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: -5)
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 6, TIF.LIMIT)

    assert not engine._fast_path_exempt(intent)


@pytest.mark.parametrize("state", [StormGuardState.HALT, StormGuardState.STORM])
def test_stormguard_reduce_exemption_blocks_cross_flat_order(tmp_path, state):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: -5)
    engine.storm_guard.state = state
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 6, TIF.LIMIT)

    assert not engine.evaluate(intent).approved


@pytest.mark.parametrize("state", [StormGuardState.HALT, StormGuardState.STORM])
def test_stormguard_reduce_exemption_allows_genuine_cover(tmp_path, state):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: -5)
    engine.storm_guard.state = state
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)

    assert engine.evaluate(intent).approved
