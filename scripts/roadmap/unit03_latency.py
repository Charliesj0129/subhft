"""Sample existing Python gateway components without contacting a broker.

The measurements include Python calls and timer overhead. They do not measure
the compiled hotpath kernel or end-to-end gateway dispatch.
"""

from __future__ import annotations

import argparse
import time
from types import SimpleNamespace

import numpy as np

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.risk.engine import RiskEngine


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")

    store = IdempotencyStore(persist_enabled=False)
    store.check_or_reserve("sample")
    store.commit("sample", True, "OK", 1)
    intent = OrderIntent(
        intent_id=1,
        strategy_id="benchmark",
        symbol="SYNTHETIC",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
    )
    engine = RiskEngine.__new__(RiskEngine)
    engine._cmd_id_lock = None
    engine._monotonic_cmd_id = 0
    engine.storm_guard = SimpleNamespace(state=StormGuardState.NORMAL)
    engine._trace_sampler = None

    for name, operation in (
        ("idempotency_hit", lambda: store.check_or_reserve("sample")),
        ("command_build", lambda: engine.create_command(intent)),
    ):
        values = np.empty(args.samples, dtype=np.int64)
        for i in range(args.samples):
            start = time.perf_counter_ns()
            operation()
            values[i] = time.perf_counter_ns() - start
        p50, p99, p9999 = np.percentile(values, (50, 99, 99.99), method="higher")
        print(f"{name} samples={args.samples} timer=perf_counter_ns p50_ns={p50} p99_ns={p99} p99.99_ns={p9999}")


if __name__ == "__main__":
    main()
