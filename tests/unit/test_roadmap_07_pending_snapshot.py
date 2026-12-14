"""Risk-side pending snapshots must include every independently fillable order."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import PositionLimitValidator


def make_engine(tmp_path, position, pending):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    return RiskEngine(
        str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: position, pending_provider=pending
    )


def order(side, qty=1, intent_type=IntentType.NEW):
    return OrderIntent(1, "s", "TEST", intent_type, side, 10000, qty, TIF.LIMIT)


def test_pending_position_limit_rejects_second_unfilled_buy(tmp_path):
    pending = [0, 0]
    engine = make_engine(tmp_path, 0, lambda *_: tuple(pending))
    assert engine.evaluate(order(Side.BUY)).approved
    pending[0] += 1
    assert not engine.evaluate(order(Side.BUY)).approved
    pending[0] -= 1
    assert engine.evaluate(order(Side.BUY)).approved


@pytest.mark.parametrize(
    ("position", "pending", "side", "qty", "approved"),
    [
        (0, (1, 0), Side.SELL, 1, True),
        (1, (0, 1), Side.SELL, 2, False),
        (-1, (1, 0), Side.BUY, 2, False),
        (0, (0, 1), Side.SELL, 1, False),
    ],
)
def test_pending_position_limit_checks_independent_fill_outcomes(tmp_path, position, pending, side, qty, approved):
    engine = make_engine(tmp_path, position, lambda *_: pending)
    assert engine.evaluate(order(side, qty)).approved is approved


@pytest.mark.parametrize("snapshot", [None, (1, -1), (True, 0), (0.5, 0), (0,), ("1", 0)])
def test_pending_position_limit_rejects_malformed_snapshot(tmp_path, snapshot):
    engine = make_engine(tmp_path, 0, lambda *_: snapshot)
    decision = engine.evaluate(order(Side.BUY))
    assert not decision.approved
    assert decision.reason_code == "PENDING_EXPOSURE_UNAVAILABLE"


def test_pending_position_limit_allows_cancel_when_snapshot_fails(tmp_path):
    def unavailable(*_):
        raise RuntimeError("unavailable")

    engine = make_engine(tmp_path, 0, unavailable)
    assert not engine.evaluate(order(Side.BUY)).approved
    assert engine.evaluate(order(Side.BUY, intent_type=IntentType.CANCEL)).approved


def test_pending_position_limit_matches_fill_subset_oracle():
    state = [0, 0, 0]
    validator = PositionLimitValidator(
        {"global_defaults": {"max_position_lots": 2}},
        position_provider=lambda *_: state[0],
        pending_provider=lambda *_: (state[1], state[2]),
    )
    cases = 0
    for net in range(-2, 3):
        for buys in range(3):
            for sells in range(3):
                if net + buys > 2 or net - sells < -2:
                    continue
                state[:] = [net, buys, sells]
                for side in (Side.BUY, Side.SELL):
                    for qty in (1, 2):
                        candidate = qty if side == Side.BUY else -qty
                        outcomes = (
                            net + b - s + filled * candidate
                            for b in range(buys + 1)
                            for s in range(sells + 1)
                            for filled in (0, 1)
                        )
                        expected = all(abs(position) <= 2 for position in outcomes)
                        assert validator.check(order(side, qty))[0] is expected
                        cases += 1
    assert cases == 108
