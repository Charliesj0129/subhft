"""Local shadow of aligned snapshot comparison and reduce-only intent policy.

Times exclude broker fetch, snapshot alignment, state publication, persistence,
and scheduling. This tool never mutates service state or places orders.
"""

from __future__ import annotations

import argparse
import time

import numpy as np

from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.hotpath.reconciliation import activate_and_check_reduce_only, compare_snapshot
from hft_platform.ops.platform_degrade import PlatformDegradeController


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1_000_000:
        parser.error("at least 1000000 samples are required")

    rng = np.random.default_rng(6106)
    symbols = tuple(f"U06_{i}" for i in range(8))
    scenarios = []
    for _ in range(256):
        local_map = {s: int(rng.integers(-4, 5)) for s in symbols if rng.integers(0, 2)}
        broker_map = {s: int(rng.integers(-4, 5)) for s in symbols if rng.integers(0, 2)}
        local = np.array([local_map.get(s, 0) for s in symbols], dtype=np.int64)
        broker = np.array([broker_map.get(s, 0) for s in symbols], dtype=np.int64)
        oracle = {
            s: local_map.get(s, 0) - broker_map.get(s, 0)
            for s in symbols
            if local_map.get(s, 0) != broker_map.get(s, 0)
        }
        scenarios.append((local_map, broker_map, local, broker, oracle))

    differences = np.zeros(len(symbols), dtype=np.int64)
    state = np.zeros(1, dtype=np.int64)
    compare_snapshot(scenarios[0][2], scenarios[0][3], differences)
    activate_and_check_reduce_only(state, 0, True)
    controller = PlatformDegradeController.__new__(PlatformDegradeController)
    controller._shadow_mode = False
    controller.reduce_only_active = True
    samples = args.samples
    timings = [np.empty(samples, dtype=np.int64) for _ in range(4)]
    snapshot_mismatches = production_mismatches = policy_mismatches = 0
    clock = time.perf_counter_ns
    for i in range(samples):
        local_map, broker_map, local, broker, oracle = scenarios[i % len(scenarios)]
        start = clock()
        count = compare_snapshot(local, broker, differences)
        timings[0][i] = clock() - start
        actual = {symbols[j] for j in range(len(symbols)) if differences[j]}
        snapshot_mismatches += actual != set(oracle) or count != len(oracle)

        start = clock()
        production = ReconciliationService._compute_discrepancies(None, local_map, broker_map)
        timings[1][i] = clock() - start
        production_mismatches += {d.symbol: d.diff for d in production} != oracle

        intent = (i // 2) % 4
        opens_risk = bool(i % 2)
        state[0] = 0
        start = clock()
        allowed = activate_and_check_reduce_only(state, intent, opens_risk)
        timings[2][i] = clock() - start
        start = clock()
        expected = controller.allow_intent(intent_type=intent, opens_risk=opens_risk)
        timings[3][i] = clock() - start
        policy_mismatches += allowed != expected or state[0] != 1

    print(
        f"samples={samples} symbols_per_snapshot={len(symbols)} scenarios={len(scenarios)} "
        f"kernel_snapshot_mismatches={snapshot_mismatches} production_snapshot_mismatches={production_mismatches} "
        f"reduce_policy_mismatches={policy_mismatches}"
    )
    for name, values in zip(
        ("kernel_snapshot", "python_snapshot", "kernel_reduce", "python_policy"), timings, strict=True
    ):
        p50, p99, p9999 = np.percentile(values, [50, 99, 99.99])
        print(f"{name} ns p50={p50:.0f} p99={p99:.0f} p99.99={p9999:.0f}")
    if snapshot_mismatches or production_mismatches or policy_mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
