"""In-kernel timing of the compiled rate limiters and the NEW-order gate.

Each sampler runs inside one njit loop and brackets exactly one kernel call with
rdtsc, so the numbers exclude Python dispatch. rdtsc is not serialized and the
loop reuses warm state on a single thread: this is a floor for the call, not an
end-to-end order latency. The unit test checks only that every call decided as
intended and that the percentile arithmetic is ordered; it asserts no wall-clock
bound, because wall-clock thresholds are flaky under load.

Run the report with:

    uv run python tests/unit/hotpath/test_hotpath_ratelimit_bench.py --samples 1000000
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import rdtsc, read_tsc
from hft_platform.hotpath.layout import CMD_WIDTH, SIDE_BUY
from hft_platform.hotpath.order_gate import ADMITTED, RELEASED, admit_new, new_gate_state, release_terminal
from hft_platform.hotpath.ratelimit import (
    RL_DENIED_GLOBAL,
    RL_DENIED_SYMBOL,
    RL_HARD,
    admit_order,
    global_admit,
    new_global_state,
    new_symbol_state,
    symbol_admit,
)
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL

SYMBOLS = 64


@njit(cache=True, nogil=True)
def sample_global_admit(samples, g):
    unexpected = 0
    for i in range(samples.size):
        start = rdtsc()
        code = global_admit(g, i)
        end = rdtsc()
        samples[i] = end - start
        unexpected += code == RL_HARD
    return unexpected


@njit(cache=True, nogil=True)
def sample_symbol_admit(samples, hdr, slot_of, slots, ring):
    unexpected = 0
    for i in range(samples.size):
        start = rdtsc()
        code = symbol_admit(hdr, slot_of, slots, ring, i & 63, i)
        end = rdtsc()
        samples[i] = end - start
        unexpected += code == RL_HARD
    return unexpected


@njit(cache=True, nogil=True)
def sample_admit_order(samples, g, hdr, slot_of, slots, ring):
    unexpected = 0
    for i in range(samples.size):
        start = rdtsc()
        code = admit_order(g, hdr, slot_of, slots, ring, i & 63, i)
        end = rdtsc()
        samples[i] = end - start
        unexpected += code == RL_DENIED_SYMBOL or code == RL_DENIED_GLOBAL
    return unexpected


@njit(cache=True, nogil=True)
def sample_gate(admit_samples, release_samples, wm, tab, st, cmds, cursors, globals_):
    unexpected = 0
    for i in range(admit_samples.size):
        cursors[TAIL] = cursors[HEAD]
        start = rdtsc()
        code = admit_new(
            wm, tab, st, 0, i + 1, False, True, i & 63, SIDE_BUY, 200_000, 1, 10, 1 << 50, 0, cmds, cursors, globals_
        )
        middle = rdtsc()
        released = release_terminal(tab, st, 0, i + 1)
        end = rdtsc()
        admit_samples[i] = middle - start
        release_samples[i] = end - middle
        unexpected += code != ADMITTED or released != RELEASED
    return unexpected


def build_state():
    g = new_global_state(1_000, 1_000, 512, capacity=1_024)
    state = new_symbol_state(10, 12, 512, SYMBOLS, SYMBOLS, capacity=16)
    return g, state


def measure(samples: int) -> dict[str, tuple[np.ndarray, int]]:
    """Run every sampler on fresh state, after a one-sample warm-up call that compiles it."""
    results = {}

    def fresh():
        g, state = build_state()
        return g, state, state.arrays()

    g, _, arrays = fresh()
    sample_global_admit(np.empty(1, dtype=np.int64), g)
    g, _, arrays = fresh()
    out = np.empty(samples, dtype=np.int64)
    results["global_admit"] = (out, sample_global_admit(out, g))

    g, _, arrays = fresh()
    sample_symbol_admit(np.empty(1, dtype=np.int64), *arrays)
    g, _, arrays = fresh()
    out = np.empty(samples, dtype=np.int64)
    results["symbol_admit"] = (out, sample_symbol_admit(out, *arrays))

    g, _, arrays = fresh()
    sample_admit_order(np.empty(1, dtype=np.int64), g, *arrays)
    g, _, arrays = fresh()
    out = np.empty(samples, dtype=np.int64)
    results["admit_order"] = (out, sample_admit_order(out, g, *arrays))

    def gate():
        wm, tab, st = new_gate_state(1, 1_024)
        return (
            wm,
            tab,
            st,
            np.zeros((64, CMD_WIDTH), dtype=np.int64),
            np.zeros(CURSOR_WORDS, dtype=np.int64),
            np.zeros(256, dtype=np.int64),
        )

    sample_gate(np.empty(1, dtype=np.int64), np.empty(1, dtype=np.int64), *gate())
    admit_out = np.empty(samples, dtype=np.int64)
    release_out = np.empty(samples, dtype=np.int64)
    unexpected = sample_gate(admit_out, release_out, *gate())
    results["gate_admit_new"] = (admit_out, unexpected)
    results["gate_release_terminal"] = (release_out, unexpected)
    return results


def percentiles(cycles: np.ndarray) -> tuple[float, float, float]:
    p50, p99, p9999 = np.percentile(cycles, (50, 99, 99.99), method="higher")
    return float(p50), float(p99), float(p9999)


def test_microbench_samples_decide_as_intended_and_percentiles_are_ordered():
    results = measure(20_000)
    assert set(results) == {"global_admit", "symbol_admit", "admit_order", "gate_admit_new", "gate_release_terminal"}
    for name, (cycles, unexpected) in results.items():
        assert unexpected == 0, name
        assert cycles.size == 20_000
        assert cycles.min() >= 0, name
        p50, p99, p9999 = percentiles(cycles)
        assert p50 <= p99 <= p9999 <= cycles.max(), name


def calibrate_ns_per_cycle() -> float:
    read_tsc()
    ns0 = time.perf_counter_ns()
    tsc0 = read_tsc()
    while time.perf_counter_ns() - ns0 < 200_000_000:
        pass
    tsc1 = read_tsc()
    ns1 = time.perf_counter_ns()
    return (ns1 - ns0) / (tsc1 - tsc0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    ns_per_cycle = calibrate_ns_per_cycle()
    for name, (cycles, unexpected) in measure(args.samples).items():
        p50, p99, p9999 = (value * ns_per_cycle for value in percentiles(cycles))
        print(
            f"path={name} samples={args.samples} timer=unserialized_rdtsc ns_per_cycle={ns_per_cycle:.6f} "
            f"p50_ns={p50:.2f} p99_ns={p99:.2f} p99.99_ns={p9999:.2f} unexpected={unexpected}"
        )
        if unexpected:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
