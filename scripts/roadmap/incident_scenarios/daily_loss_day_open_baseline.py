"""2026-10-15: a carried long re-latched the daily stop at every 05:00 reset.

Trips the real DailyLossLimitValidator with a realized loss, rolls the 21:00 UTC boundary, then delivers the first
valuation after the roll. The carried position's since-entry unrealized loss is the figure the supervisor feeds.
A tree with a day-open baseline judges only today's change and does not re-latch.
"""

from __future__ import annotations

import datetime as dt
import inspect
import sys
from pathlib import Path
from unittest.mock import patch

import _rig

SRC = _rig.pin_tree()

from hft_platform.risk.validators import DailyLossLimitValidator

PRICE_SCALE = 10_000


def to_ns(text):
    return int(dt.datetime.fromisoformat(text).timestamp() * 1e9)


def feed_mark(validator, value_scaled):
    if "complete" in inspect.signature(validator.update_unrealized).parameters:
        validator.update_unrealized(value_scaled, complete=True)
    else:
        validator.update_unrealized(value_scaled)


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    before_roll = to_ns("2026-10-15T12:00:00+00:00")
    after_roll = to_ns("2026-10-15T21:00:05+00:00")
    clock = {"now": before_roll}
    with patch("hft_platform.core.timebase.now_ns", side_effect=lambda: clock["now"]):
        validator = DailyLossLimitValidator(inputs["limits"], None)
        validator.record_pnl(inputs["strategy_id"], inputs["trip"]["realized_ntd"] * PRICE_SCALE)
        validator.check(_rig_intent(inputs))
        feed_mark(validator, inputs["carried_since_entry_unrealized_ntd"] * PRICE_SCALE)
        clock["now"] = after_roll
        feed_mark(validator, inputs["carried_since_entry_unrealized_ntd"] * PRICE_SCALE)
        relatched = bool(validator.halt_triggered)
    chain = _rig.Chain()
    chain.mark("stop_relatched_at_reset_by_carried_unrealized", relatched)
    _rig.emit(SRC, chain, {"halted_after_reset": relatched})


def _rig_intent(inputs):
    from hft_platform.contracts.strategy import IntentType, OrderIntent, Side

    return OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=200_000_000,
        qty=1,
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
