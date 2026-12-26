"""Measure the unwired compiled risk kernel; never connects to a broker.

The grid covers a deliberately limited, enumerated subset of rules. TSC samples
include timer overhead and use the existing non-serialized rdtsc intrinsic.

Exit 0 pass, 1 a mismatch or a missed limit, 2 only P99.99 missed and the host causes it.
"""

from __future__ import annotations

import argparse
import sys
import time

import numpy as np
from numba import njit

from hft_platform.hotpath import risk as r
from hft_platform.hotpath._intrinsics import rdtsc, read_tsc


P9999_LIMIT_NS = 5_000
CONTROL_SPINS = 80
SAME_RATE_FACTOR = 1.5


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


@njit(nogil=True)
def host_control(samples, spins):
    """The same timing loop around fixed arithmetic: its tail is what the host adds to any code."""
    x = 1.0
    for i in range(samples.size):
        start = rdtsc()
        for _ in range(spins):
            x = x * 1.0000001 + 1e-9
        samples[i] = rdtsc() - start
    return x


def host_sets_the_tail(kernel_slow_per_s, control_slow_per_s):
    """Whether a missed P99.99 says nothing about the kernel: a loop without it is interrupted as often.

    P99.99 is the 100th slowest of a million samples. A host that interrupts any code about 1,000 times a second
    puts about 100 of them into a loop of 0.1 s, so the percentile flips between runs of the same code.
    """
    return 0 < kernel_slow_per_s <= control_slow_per_s * SAME_RATE_FACTOR


def thresholds_met(p50, p99, p9999, decisions_per_s):
    return p50 <= 100 and p99 <= 1_000 and p9999 <= P9999_LIMIT_NS and decisions_per_s >= 10_000_000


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
    host_control(samples[:10], CONTROL_SPINS)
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
    sys.stdout.write(f"latency samples={args.samples} p50_ns={p50:.2f} p99_ns={p99:.2f} p99_99_ns={p9999:.2f}\n")
    sys.stdout.write(f"timer=nonserialized_rdtsc tsc_cycles_per_ns={cycles_per_ns:.5f} checksum={checksum}\n")
    decisions_per_s = args.samples * 1e9 / duration
    slow_cycles = P9999_LIMIT_NS * cycles_per_ns
    kernel_slow_per_s = np.count_nonzero(samples > slow_cycles) * 1e9 / duration
    start = time.perf_counter_ns()
    host_control(samples, CONTROL_SPINS)
    control_duration = time.perf_counter_ns() - start
    control_slow_per_s = np.count_nonzero(samples > slow_cycles) * 1e9 / control_duration
    sys.stdout.write(
        f"samples_over_{P9999_LIMIT_NS}_ns_per_s kernel={kernel_slow_per_s:.0f} "
        f"control_without_kernel={control_slow_per_s:.0f}\n"
    )
    sys.stdout.write(f"instrumented_decisions_per_s={decisions_per_s:.0f}\n")
    start = time.perf_counter_ns()
    mismatches, approved, rejected = combinations(ctl, rk, args.cases)
    duration = time.perf_counter_ns() - start
    rate = args.cases * 1e9 / duration
    sys.stdout.write(f"grid_cases={args.cases} approved={approved} rejected={rejected} mismatches={mismatches}\n")
    sys.stdout.write(
        f"grid_elapsed_s={duration / 1e9:.3f} grid_cases_per_s={rate:.0f} projected_1e9_s={1e9 / rate:.3f}\n"
    )
    passed = thresholds_met(p50, p99, p9999, decisions_per_s)
    sys.stdout.write(f"diagnostic_latency_and_throughput_pass={passed}\n")
    if checksum or mismatches:
        raise SystemExit(1)
    tail_only = not passed and thresholds_met(p50, p99, 0, decisions_per_s)
    if tail_only and host_sets_the_tail(kernel_slow_per_s, control_slow_per_s):
        sys.stdout.write("inconclusive: this host interrupts a loop without the kernel as often\n")
        raise SystemExit(2)
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
