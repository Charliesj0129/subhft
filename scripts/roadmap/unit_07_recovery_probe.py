"""Reproduce the position-limit gap for a local recovered position."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core.pricing import FixedPriceScaleProvider
from hft_platform.execution.positions import PositionStore
from hft_platform.risk.engine import RiskEngine


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="unit07-recovery-") as temp:
        config = Path(temp) / "risk.yaml"
        config.write_text("global_defaults:\n  max_position_lots: 1\n")
        positions = PositionStore()
        positions.load_recovery(account_id="local", symbol="TEST", net_qty=1, avg_price_scaled=10000, strategy_id="s")
        engine = RiskEngine(
            str(config),
            asyncio.Queue(),
            asyncio.Queue(),
            price_scale_provider=FixedPriceScaleProvider(),
            position_provider=positions,
        )
        intent = OrderIntent(1, "s", "TEST", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
        decision = engine.evaluate(intent)
        print(f"recovered_position=1 max_lots=1 additional_buy=1 risk_approved={decision.approved}")
        if decision.approved:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
