"""Benchmark the existing offline Greek stress-scenario implementation."""

from __future__ import annotations

import argparse
import time

from hft_platform.options.greeks import GreeksResult, PositionGreeks
from hft_platform.options.surface import VolSurface
from hft_platform.risk.stress_test import ScenarioConfig, run_stress_test


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", type=int, default=10_000)
    parser.add_argument("--positions", type=int, default=20)
    args = parser.parse_args()
    if args.scenarios < 1 or args.positions < 1:
        parser.error("scenarios and positions must be positive")
    greeks = GreeksResult(delta=0.5, gamma=0.001, theta=-50.0, vega=100.0, rho=-0.5)
    positions = [PositionGreeks(symbol=f"T{i}", qty=1, greeks=greeks) for i in range(args.positions)]
    scenarios = [ScenarioConfig(str(i), (i % 11) - 5.0, 0.05) for i in range(args.scenarios)]
    surface = VolSurface()
    start = time.perf_counter_ns()
    results = run_stress_test(positions, surface, scenarios, 20_000.0, 50.0)
    elapsed = time.perf_counter_ns() - start
    assert len(results) == args.scenarios
    print(
        f"scenarios={len(results)} positions={args.positions} elapsed_s={elapsed / 1e9:.3f} "
        f"scenarios_per_s={len(results) * 1e9 / elapsed:.0f} timer=perf_counter_ns"
    )
    if len(results) * 1e9 / elapsed < 100_000:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
