"""Compare bounded compiled arithmetic with the real Python Position per fill.

This offline tool does not alter or enable any production service. Compiled
int64 results are valid only for the small input bounds generated here.
"""

from __future__ import annotations

import argparse
import random
import time

import numpy as np
from unit05_simulator import step

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.positions import Position


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    step(0, 0, 0, 0, 1, 1_000_000, 0, 1)
    rng = random.Random(5)
    py_times = np.empty(args.count, dtype=np.int64)
    kernel_times = np.empty(args.count, dtype=np.int64)
    candidate = (0, 0, 0, 0)
    pos = Position("account", "strategy", "SYM")
    mismatches = 0
    multiplier = 1
    for i in range(args.count):
        if i % 4 == 0:
            candidate = (0, 0, 0, 0)
            pos = Position("account", "strategy", "SYM")
            multiplier = rng.choice((1, 10, 50, 200))
        amount = rng.randrange(1, 6)
        signed = amount if rng.getrandbits(1) else -amount
        price = rng.randrange(900_000, 1_100_001)
        charge = rng.randrange(100)
        event = FillEvent(
            "fill",
            "account",
            "order",
            "strategy",
            "SYM",
            Side.BUY if signed > 0 else Side.SELL,
            amount,
            price,
            charge,
            0,
            i,
            i,
        )
        t = time.perf_counter_ns()
        pos.update(event, contract_multiplier=multiplier)
        py_times[i] = time.perf_counter_ns() - t
        t = time.perf_counter_ns()
        candidate = step(*candidate, signed, price, charge, multiplier)
        kernel_times[i] = time.perf_counter_ns() - t
        mismatches += candidate != (pos.net_qty, pos.avg_price_scaled, pos.realized_pnl_scaled, pos.fees_scaled)
    print(f"inputs={args.count} mismatches={mismatches} seed=5 bounded_sequences=4_fills")
    for label, samples in (("python_position_update", py_times), ("numba_dispatch", kernel_times)):
        samples.sort()
        print(
            f"{label} samples={args.count} timer=perf_counter_ns "
            f"p50_ns={samples[args.count // 2]} p99_ns={samples[args.count * 99 // 100]} "
            f"p99_99_ns={samples[args.count * 9999 // 10000]}"
        )
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
