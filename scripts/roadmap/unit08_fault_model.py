"""Inject valid and corrupt kernel states against an independent fixed oracle."""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

from hft_platform.hotpath.risk import K_BP_START_MONO, K_BP_THR_US, K_SG_STATE, check_storm_guard, new_control


@njit(nogil=True)
def run_cases(count, ctl, states, oracle):
    mismatches = 0
    seen = np.zeros(32, dtype=np.int64)
    x = np.uint64(0xA91E1234)
    for _ in range(count):
        x ^= x << np.uint64(13)
        x ^= x >> np.uint64(7)
        x ^= x << np.uint64(17)
        case = int(x & np.uint64(31))
        state = states[case >> 2]
        exempt = (case & 2) != 0
        stalled = (case & 1) != 0
        ctl[K_SG_STATE] = state
        ctl[K_BP_THR_US] = 1
        ctl[K_BP_START_MONO] = 1 if stalled else 0
        observed = check_storm_guard(ctl, exempt, 1200)
        if observed != oracle[case]:
            mismatches += 1
        seen[case] += 1
    return mismatches, seen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=100_000_000)
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("cases must be positive")

    states = np.array([0, 1, 2, 3, -1, 4, 99, 255], dtype=np.int64)
    oracle = np.array([0, 3, 0, 0, 0, 3, 0, 0, 2, 2, 21, 21, 1, 1, 21, 21] + [1] * 16, dtype=np.int64)
    ctl, _ = new_control(1)
    run_cases(1, ctl, states, oracle)
    start = time.perf_counter()
    mismatches, seen = run_cases(args.cases, ctl, states, oracle)
    elapsed = time.perf_counter() - start
    print(
        f"cases={args.cases} corrupt_state_cases={sum(seen[16:])} mismatches={mismatches} "
        f"elapsed_s={elapsed:.3f} min_per_matrix_cell={min(seen)}"
    )
    print("32 gate combinations only; no injected process failures, threads, services, or broker.")
    if mismatches or min(seen) == 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
