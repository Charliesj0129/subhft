"""2026-04-27 and 2026-08-10: a futures order's price cap resolved to a fallback that was far below the market.

Builds the real PriceBandValidator from the strategy_limits.yaml global defaults of the tree under test, with a
symbol metadata stub that reports the recorded product type, and submits one order at the recorded price.
The validator is the platform code under test; only the symbol metadata lookup is replaced.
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


def config_defaults():
    limits_path = Path(SRC).parent / "config" / "base" / "strategy_limits.yaml"
    return (yaml.safe_load(limits_path.read_text(encoding="utf-8")) or {}).get("global_defaults", {})


def metadata_stub(product_type):
    """Stands in for the symbol metadata provider: the recorded product type, and the platform's 10000 price scale."""
    metadata = SimpleNamespace(product_type=lambda symbol: product_type)
    return SimpleNamespace(metadata=metadata, price_scale=lambda symbol: PRICE_SCALE)


def make_intent(inputs):
    return OrderIntent(
        intent_id=1,
        strategy_id=inputs["strategy_id"],
        symbol=inputs["symbol"],
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=inputs["order_price_points"] * PRICE_SCALE,
        qty=1,
    )


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    validator = PriceBandValidator(
        {"global_defaults": config_defaults(), "strategies": {}},
        metadata_stub(inputs["metadata_product_type"]),
    )
    admitted, reason = validator.check(make_intent(inputs))
    cap_ntd = None
    if not admitted and "PRICE_EXCEEDS_CAP" in str(reason):
        cap_ntd = int(str(reason).rsplit(">", 1)[1].strip()) // PRICE_SCALE
    chain = _rig.Chain()
    chain.mark("order_rejected_by_price_cap", not admitted and cap_ntd is not None)
    _rig.emit(SRC, chain, {"admitted": bool(admitted), "cap_ntd": cap_ntd})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
