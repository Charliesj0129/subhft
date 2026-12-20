"""2026-09-11: a closing fill's PnL sits in both halves of the daily-loss total and halts a rising book.

Replays a positive mark, a closing fill booked while that mark is still counted, and the mark reset to zero
through the real DailyLossLimitValidator configured with the soft and hard limits of the public source defaults.
"""

from __future__ import annotations

import re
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


def ntd(amount):
    return int(amount * PRICE_SCALE)


def numbers_in(reason):
    return [int(value) for value in re.findall(r"=(\d+)", reason)]


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    validator = DailyLossLimitValidator(inputs["limits"], None)
    chain = _rig.Chain()
    verdicts = []
    peak_seen = 0
    for step in inputs["sequence"]:
        if step["event"] == "mark_to_market":
            validator.update_unrealized(ntd(step["unrealized_ntd"]))
        elif step["event"] == "closing_fill":
            validator.record_pnl(inputs["strategy_id"], ntd(step["realized_ntd"]))
        else:
            verdicts.append(validator.check(make_intent(inputs)))
            peak_seen = max(peak_seen, getattr(validator, "_peak_pnl_scaled", 0) or 0)
    final_total = sum(validator._accumulated_loss.values()) + validator._unrealized_pnl
    ok, reason = verdicts[-1]
    figures = numbers_in(reason) if not ok else []
    true_peak_ntd = max(step.get("realized_ntd", 0) for step in inputs["sequence"])
    chain.mark("peak_latched_above_true_book", peak_seen > ntd(true_peak_ntd))
    chain.mark("halt_on_retracement_that_never_happened", not ok and "PEAK_DRAWDOWN" in reason)
    _rig.emit(
        SRC,
        chain,
        {
            "halted": not ok,
            "reason_kind": reason.split(":")[0],
            "reported_drawdown_ntd": figures[0] // PRICE_SCALE if figures else None,
            "reported_limit_ntd": figures[1] // PRICE_SCALE if len(figures) > 1 else None,
            "true_total_ntd": final_total // PRICE_SCALE,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
