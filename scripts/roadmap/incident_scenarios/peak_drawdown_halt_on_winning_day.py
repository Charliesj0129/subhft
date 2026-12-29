"""2026-10-22: the peak-drawdown give-back rule halted a day that was still profitable.

Feeds the real DailyLossLimitValidator a day that peaks at 3,760 NTD and gives back 2,490 NTD, leaving the day
1,270 NTD up. An order check follows each closing fill, as the strategy's own intents would, because the peak is
recorded on the check path. The tree under test decides whether the give-back rule halts the day.
"""

from __future__ import annotations

import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import DailyLossLimitValidator

PRICE_SCALE = 10_000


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


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    validator = DailyLossLimitValidator(inputs["limits"], None)
    verdict = (True, "OK")
    for step in inputs["steps"]:
        validator.record_pnl(inputs["strategy_id"], step["realized_ntd"] * PRICE_SCALE)
        verdict = validator.check(make_intent(inputs))
    total_ntd = sum(validator._accumulated_loss.values()) // PRICE_SCALE
    halted = bool(validator.halt_triggered) or not verdict[0]
    loser = DailyLossLimitValidator(inputs["limits"], None)
    loser.record_pnl(inputs["strategy_id"], -(inputs["limits"]["intraday_pnl"]["hard_limit_ntd"] + 10) * PRICE_SCALE)
    loser.check(make_intent(inputs))
    losing_day_halts = bool(loser.halt_triggered)
    chain = _rig.Chain()
    chain.mark("halted_on_profitable_day", halted and total_ntd > 0)
    _rig.emit(SRC, chain, {
        "halted": halted,
        "total_pnl_positive": total_ntd > 0,
        "losing_day_past_the_limit_still_halts": losing_day_halts,
    })


if __name__ == "__main__":
    main(Path(sys.argv[1]))
