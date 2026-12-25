"""2026-08-21: daily-loss limits were converted to accumulator units at one tenth of their configured NTD value.

Feeds the real DailyLossLimitValidator one realized loss at the recorded soft probe (50 NTD, five adverse TMF
points) and one at the recorded hard probe (670 NTD), each on a fresh validator configured with the recorded
soft limit of 500 NTD and hard limit of 5000 NTD. A correct conversion fires neither limit at these losses.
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


def soft_fired_at(inputs, loss_ntd):
    validator = DailyLossLimitValidator(inputs["limits"], None)
    validator.record_pnl(inputs["strategy_id"], -loss_ntd * PRICE_SCALE)
    ok, reason = validator.check(make_intent(inputs))
    return (not ok) and "SOFT" in str(reason).upper()


def hard_halted_at(inputs, loss_ntd):
    validator = DailyLossLimitValidator(inputs["limits"], None)
    validator.record_pnl(inputs["strategy_id"], -loss_ntd * PRICE_SCALE)
    validator.check(make_intent(inputs))
    return bool(validator.halt_triggered)


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    soft_loss = inputs["soft_probe"]["realized_loss_ntd"]
    hard_loss = inputs["hard_probe"]["realized_loss_ntd"]
    soft_fired = soft_fired_at(inputs, soft_loss)
    hard_halted = hard_halted_at(inputs, hard_loss)
    halted_past_limit = hard_halted_at(inputs, inputs["limits"]["intraday_pnl"]["hard_limit_ntd"] + 10)
    chain = _rig.Chain()
    chain.mark("soft_limit_fired_at_50_ntd_loss", soft_fired)
    chain.mark("hard_limit_halted_at_670_ntd_loss", hard_halted)
    _rig.emit(
        SRC,
        chain,
        {
            "soft_fired_at_50_ntd": soft_fired,
            "hard_halted_at_670_ntd": hard_halted,
            "hard_halted_past_the_configured_limit": halted_past_limit,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
