"""Measure the unwired compiled risk kernel; never connects to a broker.

The grid covers a deliberately limited, enumerated subset of rules. TSC samples
include timer overhead and use the existing non-serialized rdtsc intrinsic.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

from hft_platform.hotpath import risk as r
from hft_platform.hotpath._intrinsics import rdtsc, read_tsc


@njit(nogil=True)
def latency(ctl, rk, samples):
    codes = 0
    for i in range(samples.size):
        start = rdtsc()
        code, a, b = r.risk_check_new(ctl, rk, 0, i & 1, 10000 + (i & 1), 1, 0, 0)
        end = rdtsc()
        samples[i] = end - start
        codes += code + a + b
    return codes


@njit(nogil=True)
def combinations(ctl, rk, count):
    mismatches = approved = rejected = 0
    for i in range(count):
        x = i
        enabled = x % 2
        x //= 2
        storm = x % 2
        x //= 2
        price = (x % 100 + 1) * 10000
        x //= 100
        qty = x % 100 + 1
        x //= 100
        cap = (x % 10 + 1) * 20000
        x //= 10
        max_notional = (x % 10 + 1) * 100000
        x //= 10
        max_lots = x % 5 + 1
        x //= 5
        symbol_notional = (x % 5 + 1) * 200000
        x //= 5
        multiplier = x % 10 + 1
        ctl[r.K_TRADING_ENABLED] = enabled
        ctl[r.K_SG_STATE] = storm * r.SG_STORM
        ctl[r.K_MAX_LOTS] = max_lots
        rk[0, r.RK_PRICE_CAP] = cap
        rk[0, r.RK_MAX_NOTIONAL] = max_notional
        rk[0, r.RK_PER_SYM_NOTIONAL] = symbol_notional
        rk[0, r.RK_MULT] = multiplier
        code, _, _ = r.risk_check_new(ctl, rk, 0, 0, price, qty, 0, 0)
        expected = (
            enabled == 1
            and storm == 0
            and price <= cap
            and price * qty * multiplier <= max_notional
            and price * qty * multiplier <= symbol_notional
            and qty <= max_lots
        )
        actual = code == r.R_OK
        mismatches += actual != expected
        approved += actual
        rejected += not actual
    return mismatches, approved, rejected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--cases", type=int, default=1_000_000_000)
    args = parser.parse_args()
    if args.samples < 1 or not 0 < args.cases <= 1_000_000_000:
        parser.error("samples must be positive and cases must be in 1..1000000000")
    ctl, rk = r.new_control(1)
    ctl[r.K_TRADING_ENABLED] = 1
    ctl[r.K_PUBLISH_MAX_AGE] = 1
    ctl[r.K_DL_OPEN_OK] = 1
    ctl[r.K_DL_VALID_UNTIL] = 1
    ctl[r.K_MAX_LOTS] = 10
    rk[0, r.RK_VALID] = 1
    rk[0, r.RK_PRICE_CAP] = 1_000_000
    rk[0, r.RK_MAX_NOTIONAL] = 100_000_000
    rk[0, r.RK_PER_SYM_NOTIONAL] = 100_000_000
    rk[0, r.RK_MULT] = 1
    samples = np.empty(args.samples, dtype=np.int64)
    read_tsc()
    latency(ctl, rk, samples[:10])
    combinations(ctl, rk, 1)

    begin_ns = time.perf_counter_ns()
    begin_tsc = read_tsc()
    while time.perf_counter_ns() - begin_ns < 200_000_000:
        pass
    end_tsc = read_tsc()
    end_ns = time.perf_counter_ns()
    cycles_per_ns = (end_tsc - begin_tsc) / (end_ns - begin_ns)
    ctl[r.K_TRADING_ENABLED] = 1
    ctl[r.K_SG_STATE] = 0
    ctl[r.K_MAX_LOTS] = 10
    rk[0, r.RK_PRICE_CAP] = 1_000_000
    rk[0, r.RK_MAX_NOTIONAL] = 100_000_000
    rk[0, r.RK_PER_SYM_NOTIONAL] = 100_000_000
    rk[0, r.RK_MULT] = 1
    start = time.perf_counter_ns()
    checksum = latency(ctl, rk, samples)
    duration = time.perf_counter_ns() - start
    p50, p99, p9999 = np.percentile(samples / cycles_per_ns, [50, 99, 99.99])
    print(f"latency samples={args.samples} p50_ns={p50:.2f} p99_ns={p99:.2f} p99_99_ns={p9999:.2f}")
    print(f"timer=nonserialized_rdtsc tsc_cycles_per_ns={cycles_per_ns:.5f} checksum={checksum}")
    print(f"instrumented_decisions_per_s={args.samples * 1e9 / duration:.0f}")
    start = time.perf_counter_ns()
    mismatches, approved, rejected = combinations(ctl, rk, args.cases)
    duration = time.perf_counter_ns() - start
    rate = args.cases * 1e9 / duration
    print(f"grid_cases={args.cases} approved={approved} rejected={rejected} mismatches={mismatches}")
    print(f"grid_elapsed_s={duration / 1e9:.3f} grid_cases_per_s={rate:.0f} projected_1e9_s={1e9 / rate:.3f}")
    latency_ok = p50 <= 100 and p99 <= 1_000 and p9999 <= 5_000
    print(f"diagnostic_latency_thresholds_pass={latency_ok}")
    if checksum or mismatches or not latency_ok:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
