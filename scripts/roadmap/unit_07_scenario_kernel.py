"""Compare an offline compiled Greek stress model with the Python implementation.

The Monte Carlo workload uses independent normal spot and volatility shocks.
This is an approximation, not a repricing model or a live risk service.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

from hft_platform.options.greeks import GreeksResult, PositionGreeks
from hft_platform.options.surface import VolSurface
from hft_platform.risk.stress_test import ScenarioConfig, run_stress_test


@njit(nogil=True)
def scenario_kernel(qty, delta, gamma, vega, shifts, vols, spot, multiplier, pnl, after_delta):
    for i in range(len(shifts)):
        ds = spot * shifts[i] / 100.0
        total = 0.0
        for j in range(len(qty)):
            change = delta[j] * ds + 0.5 * gamma[j] * ds * ds + vega[j] * vols[i] * 100.0
            total += qty[j] * change * multiplier
            after_delta[i, j] = delta[j] + gamma[j] * ds
        pnl[i] = total


@njit(nogil=True)
def monte_carlo_kernel(spot_shocks, vol_shocks, delta_sum, gamma_sum, vega_sum, pnl):
    for i in range(len(pnl)):
        ds = spot_shocks[i]
        pnl[i] = delta_sum * ds + 0.5 * gamma_sum * ds * ds + vega_sum * vol_shocks[i] * 100.0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenarios", type=int, default=100_000)
    parser.add_argument("--positions", type=int, default=20)
    parser.add_argument("--samples", type=int, default=10_000_000)
    args = parser.parse_args()
    if min(args.scenarios, args.positions, args.samples) < 1:
        parser.error("counts must be positive")
    n = args.positions
    qty = np.array([(-1 if i % 3 == 0 else 1) * (i % 4 + 1) for i in range(n)], dtype=np.int64)
    delta = np.array([0.1 + (i % 7) * 0.05 for i in range(n)], dtype=np.float64)
    gamma = np.array([0.0001 * (i % 5 + 1) for i in range(n)], dtype=np.float64)
    vega = np.array([20.0 + (i % 11) for i in range(n)], dtype=np.float64)
    shifts = (np.arange(args.scenarios) % 101 - 50).astype(np.float64) / 10.0
    vols = (np.arange(args.scenarios) % 21 - 10).astype(np.float64) / 100.0
    pnl = np.empty(args.scenarios)
    after_delta = np.empty((args.scenarios, n))
    scenario_kernel(qty, delta, gamma, vega, shifts[:1], vols[:1], 20_000.0, 50.0, pnl[:1], after_delta[:1])
    start = time.perf_counter_ns()
    scenario_kernel(qty, delta, gamma, vega, shifts, vols, 20_000.0, 50.0, pnl, after_delta)
    elapsed = time.perf_counter_ns() - start
    positions = [
        PositionGreeks(str(i), int(qty[i]), GreeksResult(delta[i], gamma[i], -1.0, vega[i], 0.0)) for i in range(n)
    ]
    oracle_count = min(args.scenarios, 1000)
    scenarios = [ScenarioConfig(str(i), shifts[i], vols[i]) for i in range(oracle_count)]
    expected = run_stress_test(positions, VolSurface(), scenarios, 20_000.0, 50.0)
    errors = sum(
        not np.isclose(pnl[i], expected[i].pnl_ntd, rtol=1e-12, atol=1e-8)
        or any(
            not np.isclose(after_delta[i, j], expected[i].greeks_after[j].greeks.delta, rtol=1e-12, atol=1e-12)
            for j in range(n)
        )
        for i in range(oracle_count)
    )
    spot_moves = 20_000.0 * shifts / 100.0
    oracle_pnl = np.zeros(args.scenarios)
    full_errors = np.zeros(args.scenarios, dtype=np.bool_)
    for j in range(n):
        oracle_pnl += qty[j] * (delta[j] * spot_moves + 0.5 * gamma[j] * spot_moves**2 + vega[j] * vols * 100) * 50
        full_errors |= ~np.isclose(after_delta[:, j], delta[j] + gamma[j] * spot_moves, rtol=1e-12, atol=1e-12)
    full_errors |= ~np.isclose(pnl, oracle_pnl, rtol=1e-12, atol=1e-8)
    full_error_count = np.count_nonzero(full_errors)
    print(
        f"scenarios={args.scenarios} positions={n} scenarios_per_s={args.scenarios * 1e9 / elapsed:.0f} "
        f"python_oracle_scenarios={oracle_count} mismatches={errors} "
        f"vector_oracle_scenarios={args.scenarios} mismatches={full_error_count}"
    )
    dsum = sum(float(qty[i]) * delta[i] * 50.0 for i in range(n))
    gsum = sum(float(qty[i]) * gamma[i] * 50.0 for i in range(n))
    vsum = sum(float(qty[i]) * vega[i] * 50.0 for i in range(n))
    mc_pnl = np.empty(args.samples)
    seed = np.zeros(1)
    monte_carlo_kernel(seed, seed, dsum, gsum, vsum, mc_pnl[:1])
    rng = np.random.default_rng(7)
    start = time.perf_counter_ns()
    spot_shocks = rng.normal(0.0, 200.0, args.samples)
    vol_shocks = rng.normal(0.0, 0.02, args.samples)
    monte_carlo_kernel(spot_shocks, vol_shocks, dsum, gsum, vsum, mc_pnl)
    mc_elapsed = time.perf_counter_ns() - start
    oracle_n = min(args.samples, 1000)
    mc_expected = run_stress_test(
        positions,
        VolSurface(),
        [ScenarioConfig(str(i), spot_shocks[i] / 200.0, vol_shocks[i]) for i in range(oracle_n)],
        20_000.0,
        50.0,
    )
    mc_errors = sum(not np.isclose(mc_pnl[i], mc_expected[i].pnl_ntd, rtol=1e-12, atol=1e-8) for i in range(oracle_n))
    mc_full_errors = 0
    for start_index in range(0, args.samples, 100_000):
        stop = min(start_index + 100_000, args.samples)
        ds = spot_shocks[start_index:stop]
        dv = vol_shocks[start_index:stop]
        expected_pnl = np.zeros(stop - start_index)
        for j in range(n):
            expected_pnl += qty[j] * (delta[j] * ds + 0.5 * gamma[j] * ds**2 + vega[j] * dv * 100) * 50
        mc_full_errors += np.count_nonzero(~np.isclose(mc_pnl[start_index:stop], expected_pnl, rtol=1e-12, atol=1e-8))
    rate = args.samples * 1e9 / mc_elapsed
    print(
        f"mc_samples={args.samples} samples_per_s={rate:.0f} python_oracle_samples={oracle_n} "
        f"mismatches={mc_errors} vector_oracle_samples={args.samples} mismatches={mc_full_errors} "
        f"mean_pnl={mc_pnl.mean():.3f} includes_rng=true"
    )
    if (
        errors
        or full_error_count
        or mc_errors
        or mc_full_errors
        or args.scenarios * 1e9 / elapsed < 100_000
        or rate < 10_000_000
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
