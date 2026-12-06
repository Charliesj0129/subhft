"""Compare the risk kernel and real Python engine on identical local inputs.

This deterministic NEW-order fixture varies net position, price, quantity and
side; it is not live wiring or proof of parity across all risk rules. Pending
orders are absent. Slow kernel codes are reported separately.
"""

from __future__ import annotations

import argparse
import asyncio
import tempfile
import time
from pathlib import Path

import numpy as np

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core.pricing import FixedPriceScaleProvider
from hft_platform.hotpath import risk
from hft_platform.risk.engine import RiskEngine


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=5000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("samples must be positive")
    ctl, rk = risk.new_control(1)
    ctl[risk.K_TRADING_ENABLED] = 1
    ctl[risk.K_PUBLISH_MAX_AGE] = 1
    ctl[risk.K_DL_OPEN_OK] = 1
    ctl[risk.K_DL_VALID_UNTIL] = 1
    ctl[risk.K_MAX_LOTS] = 5
    rk[0, risk.RK_VALID] = 1
    rk[0, risk.RK_PRICE_CAP] = 500 * 10_000
    rk[0, risk.RK_MAX_NOTIONAL] = 1200 * 10_000
    rk[0, risk.RK_PER_SYM_NOTIONAL] = 800 * 10_000
    rk[0, risk.RK_MULT] = 1
    risk.risk_check_new(ctl, rk, 0, 0, 10_000, 1, 0, 0)
    python_ns = np.empty(args.samples, dtype=np.int64)
    kernel_ns = np.empty(args.samples, dtype=np.int64)
    mismatches = slow = 0
    position = [0]
    with tempfile.TemporaryDirectory(prefix="unit07-shadow-") as temp:
        config = Path(temp) / "risk.yaml"
        config.write_text(
            "global_defaults:\n  max_price_cap: 500\n  max_notional: 1200\n"
            "  per_symbol_max_notional: 800\n  max_position_lots: 5\n"
        )
        engine = RiskEngine(
            str(config),
            asyncio.Queue(),
            asyncio.Queue(),
            price_scale_provider=FixedPriceScaleProvider(),
            position_provider=lambda *_: position[0],
        )
        for i in range(args.samples):
            price = (i % 70) * 100_000
            side_index = (i // 70) % 3
            side = (Side.BUY, Side.SELL, 2)[side_index]
            qty = (i // 210) % 8
            position[0] = (i // 1680) % 15 - 7
            rk[0, risk.RK_NET] = position[0]
            intent = OrderIntent(i, "shadow", "LOCAL", IntentType.NEW, side, price, qty, TIF.LIMIT)
            start = time.perf_counter_ns()
            decision = engine.evaluate(intent)
            python_ns[i] = time.perf_counter_ns() - start
            start = time.perf_counter_ns()
            code, _, _ = risk.risk_check_new(ctl, rk, 0, int(side), price, qty, 0, 0)
            kernel_ns[i] = time.perf_counter_ns() - start
            if code >= risk.SLOW_FIRST:
                slow += 1
            else:
                mismatches += decision.approved != (code == risk.R_OK)
    py = np.percentile(python_ns, [50, 99, 99.99])
    kern = np.percentile(kernel_ns, [50, 99, 99.99])
    print(f"samples={args.samples} mismatches={mismatches} slow={slow}")
    print(f"python_call_ns_p50={py[0]:.0f} p99={py[1]:.0f} p99_99={py[2]:.0f}")
    print(f"kernel_python_call_ns_p50={kern[0]:.0f} p99={kern[1]:.0f} p99_99={kern[2]:.0f}")
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
