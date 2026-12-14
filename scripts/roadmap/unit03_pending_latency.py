"""Time R47.on_order's local terminal callback, excluding queues and broker I/O."""

from __future__ import annotations

import argparse
import logging
import time

import numpy as np
import structlog

from hft_platform.contracts.execution import OrderEvent, OrderStatus
from hft_platform.contracts.strategy import Side
from hft_platform.strategies.r47_maker import R47MakerStrategy


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    strategy = R47MakerStrategy(strategy_id="benchmark", max_pos=1)
    event = OrderEvent(
        order_id="synthetic",
        strategy_id="benchmark",
        symbol="SYNTHETIC",
        status=OrderStatus.CANCELLED,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=1_000_000,
        side=Side.BUY,
        ingest_ts_ns=0,
        broker_ts_ns=0,
        client_order_id="benchmark:1",
    )
    samples = np.empty(args.samples, dtype=np.int64)
    for i in range(args.samples):
        strategy._pending_buy[event.symbol] = 1
        start = time.perf_counter_ns()
        strategy.on_order(event)
        samples[i] = time.perf_counter_ns() - start
        if strategy._pending_buy[event.symbol] != 0:
            raise RuntimeError("pending slot was not released")
    p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher")
    print(
        f"path=R47_on_order_only samples={args.samples} timer=perf_counter_ns "
        f"p50_ns={p50} p99_ns={p99} p99.99_ns={p9999} missing_releases=0"
    )


if __name__ == "__main__":
    main()
