"""2026-08-10: the live front month matched no per-symbol price cap and fell to the generic futures cap.

Builds the real PriceBandValidator from the strategy_limits.yaml of the tree under test and searches for the
highest price it admits for the recorded symbol, then asks about the recorded market level. Only the symbol
metadata lookup is replaced.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import _rig

SRC = _rig.pin_tree()

import yaml

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.validators import PriceBandValidator

PRICE_SCALE = 10_000
SEARCH_CEILING_NTD = 100_000_000


def make_validator():
    limits_path = Path(SRC).parent / "config" / "base" / "strategy_limits.yaml"
    defaults = yaml.safe_load(limits_path.read_text(encoding="utf-8"))["global_defaults"]
    metadata = SimpleNamespace(product_type=lambda symbol: "future")
    provider = SimpleNamespace(metadata=metadata, price_scale=lambda symbol: PRICE_SCALE)
    return PriceBandValidator({"global_defaults": defaults, "strategies": {}}, provider), defaults


def admits(validator, inputs, price_ntd):
    intent = OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=price_ntd * PRICE_SCALE,
        qty=1,
    )
    return bool(validator.check(intent)[0])


def effective_cap_ntd(validator, inputs):
    low, high = 1, SEARCH_CEILING_NTD
    while low < high:
        middle = (low + high + 1) // 2
        if admits(validator, inputs, middle):
            low = middle
        else:
            high = middle - 1
    return low


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    validator, defaults = make_validator()
    market = inputs["market_level_points"]
    cap = effective_cap_ntd(validator, inputs)
    generic = cap == int(defaults["max_price_cap_futures"])
    thin = (cap - market) * 100 < 15 * market
    chain = _rig.Chain()
    chain.mark("front_month_capped_by_generic_futures_cap", generic)
    chain.mark("headroom_over_market_below_15_percent", thin)
    _rig.emit(
        SRC,
        chain,
        {
            "market_price_admitted": admits(validator, inputs, market),
            "cap_is_the_generic_futures_cap": generic,
            "headroom_below_15_percent": thin,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
