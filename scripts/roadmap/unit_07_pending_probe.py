"""Compare the default path and an explicitly simulated pending snapshot."""

import asyncio
import tempfile
from pathlib import Path

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


def main():
    with tempfile.TemporaryDirectory(prefix="unit07-pending-") as temp:
        config = Path(temp) / "risk.yaml"
        config.write_text("global_defaults:\n  max_position_lots: 1\n")
        engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
        first = OrderIntent(1, "s", "TEST", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
        second = OrderIntent(2, "s", "TEST", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
        decisions = (engine.evaluate(first).approved, engine.evaluate(second).approved)
        pending = [0, 0]
        model = RiskEngine(
            str(config),
            asyncio.Queue(),
            asyncio.Queue(),
            position_provider=lambda *_: 0,
            pending_provider=lambda *_: (pending[0], pending[1]),
        )
        model_first = model.evaluate(first).approved
        if model_first:
            pending[0] += first.qty
        modeled_decisions = (model_first, model.evaluate(second).approved)
        print(f"position_limit=1 starting_position=0 unfilled_buys=2 default_approvals={decisions}")
        print(f"simulated_external_pending_snapshot approvals={modeled_decisions}")
        if decisions != (True, False):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
