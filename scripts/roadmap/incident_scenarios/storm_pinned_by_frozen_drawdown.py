"""2026-09-08: a drawdown STORM pinned a flat strategy for 8 h 29 min.

On a tree whose StormGuard accepts a drawdown reading, drives the real guard into a drawdown STORM, ages it past
the release delay, and asks the real validate() whether a flat strategy may open. On a tree without a drawdown
input the drawdown cannot enter STORM at all, so the chain stays empty and the pin is absent by construction.
A latency STORM is run on every tree as a control: it must still block a flat strategy, which shows the gate ran.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk.storm_guard import StormGuard

BLOCKED_REASON = "STORMGUARD_STORM_BLOCKED"


def make_guard():
    metrics = MagicMock()
    with patch("hft_platform.risk.storm_guard.MetricsRegistry.get", return_value=metrics):
        guard = StormGuard()
    guard.metrics = metrics
    return guard


def make_intent(inputs, side):
    return OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=side,
        price=5_000_000,
        qty=1,
    )


def age_storm(guard, seconds=10_000.0):
    """Age the STORM stamp without crossing the monotonic clock's zero sentinel, as the fix's own tests do."""
    entered = guard._storm_entry_ts
    if entered <= 0.0:
        return
    aged = min(seconds, entered / 2.0)
    guard._storm_entry_ts = entered - aged
    if hasattr(guard.thresholds, "drawdown_flat_release_after_s"):
        guard.thresholds.drawdown_flat_release_after_s = aged / 2.0


def drawdown_input_accepted():
    return "drawdown_bps" in inspect.signature(StormGuard.update).parameters


def run_drawdown_side(inputs, chain):
    """Return (pinned, drawdown_reached_storm) for a flat strategy on this tree."""
    guard = make_guard()
    guard.set_position_provider(lambda symbol, strategy_id: inputs["flat_position"])
    drawdown = inputs["drawdown_bps"]
    guard.update(drawdown_bps=drawdown)
    reached = guard.state is StormGuardState.STORM
    chain.mark("drawdown_crossed_storm_threshold", reached)
    if not reached:
        return False, False
    age_storm(guard)
    allowed, _reason = guard.validate(make_intent(inputs, Side.BUY))
    pinned = not allowed
    chain.mark("flat_strategy_intent_blocked", pinned)
    guard.update(drawdown_bps=drawdown)
    chain.mark("drawdown_held_without_fills", guard.state is StormGuardState.STORM)
    return pinned, True


def latency_control_blocks_flat(inputs):
    """Control: a latency STORM must still block a flat strategy on this tree."""
    guard = make_guard()
    guard.set_position_provider(lambda symbol, strategy_id: inputs["flat_position"])
    guard.update(latency_us=inputs["control_latency_us"])
    if guard.state is not StormGuardState.STORM:
        return False
    allowed, reason = guard.validate(make_intent(inputs, Side.BUY))
    return (not allowed) and reason == BLOCKED_REASON


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain = _rig.Chain()
    if drawdown_input_accepted():
        pinned, _reached = run_drawdown_side(inputs, chain)
    else:
        pinned = False
    control = latency_control_blocks_flat(inputs)
    _rig.emit(
        SRC,
        chain,
        {
            "drawdown_storm_pins_flat_strategy": pinned,
            "latency_storm_blocks_flat_strategy": control,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
