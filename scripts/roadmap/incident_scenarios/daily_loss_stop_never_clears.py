"""2026-08-26: the daily-loss stop latched at 14:24Z and was never released at the 05:00 Taipei roll.

Trips the hard limit with the recorded realized loss, then feeds the validator the once-per-tick
mark-to-market the supervisor feeds it, across the 21:00Z boundary and into the next day.
"""

from __future__ import annotations

import datetime as dt
import inspect
import sys
from pathlib import Path
from unittest.mock import patch

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import DailyLossLimitValidator

PRICE_SCALE = 10_000


def to_ns(text):
    return int(dt.datetime.fromisoformat(text).timestamp() * 1e9)


def make_intent(inputs):
    return OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=200_000_000,
        qty=1,
    )


def feed_mark(validator, value_scaled):
    if "complete" in inspect.signature(validator.update_unrealized).parameters:
        validator.update_unrealized(value_scaled, complete=True)
    else:
        validator.update_unrealized(value_scaled)


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    clock = {"now": to_ns(inputs["trip"]["at_utc"]) - 1_000_000_000}
    with patch("hft_platform.core.timebase.now_ns", side_effect=lambda: clock["now"]):
        validator = DailyLossLimitValidator(inputs["limits"], None)
        clock["now"] = to_ns(inputs["trip"]["at_utc"])
        validator.record_pnl(inputs["strategy_id"], inputs["trip"]["realized_ntd"] * PRICE_SCALE)
        validator.check(make_intent(inputs))
        halted_at_trip = bool(validator.halt_triggered)
        boundary_ns = to_ns(inputs["boundary_utc"])
        still_halted_after_boundary = []
        for tick in inputs["ticks"]:
            clock["now"] = to_ns(tick["at_utc"])
            feed_mark(validator, tick["unrealized_ntd"] * PRICE_SCALE)
            if clock["now"] > boundary_ns:
                still_halted_after_boundary.append(bool(validator.halt_triggered))
    held_through = bool(still_halted_after_boundary) and all(still_halted_after_boundary)
    chain = _rig.Chain()
    chain.mark("hard_limit_latched_on_realized_loss", halted_at_trip)
    chain.mark("stop_survives_the_daily_roll_with_working_mark_to_market", held_through)
    _rig.emit(
        SRC,
        chain,
        {"stop_latched_by_realized_loss": halted_at_trip, "stop_held_at_every_tick_after_the_roll": held_through},
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
