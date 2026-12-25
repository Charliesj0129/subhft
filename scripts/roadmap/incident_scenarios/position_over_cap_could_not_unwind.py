"""2026-09-04: a position over its cap cannot be walked back to flat.

TMFI6 sits at -5 lots against max_position_lots 1. The real PositionLimitValidator
gates each covering BUY 1 intent. Every approved cover is applied as a broker fill,
and the walk stops at flat or when the step budget runs out.
"""

from __future__ import annotations

import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import PositionLimitValidator


class UnitPriceScale:
    """Stands in for symbol metadata, which is outside the process."""

    def price_scale(self, symbol: str) -> int:
        return 1


def cover_intent(intent_id: int, symbol: str) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="R47",
        symbol=symbol,
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=374780000,
        qty=1,
    )


def run(inputs):
    chain = _rig.Chain()
    state = {"position": inputs["start_position_lots"]}
    cap = inputs["max_position_lots"]
    config = {"global_defaults": {"max_position_lots": cap}, "strategies": {}}
    validator = PositionLimitValidator(
        config,
        price_scale_provider=UnitPriceScale(),
        position_provider=lambda symbol, strategy_id: state["position"],
    )
    first_rejected = None
    for step in range(inputs["walk_steps"]):
        if state["position"] == 0:
            break
        approved, _reason = validator.check(cover_intent(step + 1, inputs["symbol"]))
        if first_rejected is None:
            first_rejected = not approved
        if approved:
            state["position"] += 1
    final = state["position"]
    chain.mark("position_over_cap", abs(inputs["start_position_lots"]) > cap)
    chain.mark("covering_intent_rejected_by_cap", bool(first_rejected))
    chain.mark("position_stuck_over_cap", final != 0 and abs(final) > cap)
    return chain, {"final_position_lots": final, "reached_flat": final == 0}


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = run(inputs)
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
