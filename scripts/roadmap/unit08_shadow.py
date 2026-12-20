"""Compare existing kernel gate to StormGuard for a constrained NEW-order matrix."""

from __future__ import annotations

import contextlib
import os
import time

import numpy as np

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.hotpath.risk import (
    K_BP_START_MONO,
    K_BP_THR_US,
    K_SG_STATE,
    R_BACKPRESSURE,
    R_OK,
    R_STORM_BLOCKED,
    R_STORM_HALT,
    S_EXEMPT,
    check_storm_guard,
    new_control,
)
from hft_platform.risk.storm_guard import StormGuard


def main() -> None:
    ctl, _ = new_control(1)
    python_ns = []
    kernel_ns = []
    mismatches = 0
    count = 0
    check_storm_guard(ctl, False, 1200)
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        for state in StormGuardState:
            for exempt in (False, True):
                for backpressure in (False, True):
                    guard = StormGuard(halt_exempt_strategies=frozenset({"s"}) if exempt else None)
                    guard.state = state
                    guard.thresholds.broker_backpressure_silence_us = 1
                    guard.set_broker_stall_provider(lambda stalled=backpressure: 1200 if stalled else 0)
                    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.BUY, 10000, 1)
                    ctl[K_SG_STATE] = int(state)
                    ctl[K_BP_THR_US] = 1
                    ctl[K_BP_START_MONO] = 1 if backpressure else 0
                    for _ in range(100):
                        start = time.perf_counter_ns()
                        decision = guard.validate(intent)
                        python_ns.append(time.perf_counter_ns() - start)
                        start = time.perf_counter_ns()
                        code = check_storm_guard(ctl, exempt, 1200)
                        kernel_ns.append(time.perf_counter_ns() - start)
                        expected = {
                            R_OK: True,
                            R_BACKPRESSURE: False,
                            R_STORM_BLOCKED: False,
                            R_STORM_HALT: False,
                            S_EXEMPT: True,
                        }[code]
                        mismatches += decision[0] != expected
                        count += 1
    print(f"cases={count} mismatches={mismatches}; NEW only, no positions or concurrency")
    for name, samples in (("python", python_ns), ("kernel", kernel_ns)):
        p50, p99, p9999 = np.percentile(samples, [50, 99, 99.99])
        print(f"{name} p50_ns={p50:.0f} p99_ns={p99:.0f} p99_99_ns={p9999:.0f}")
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
