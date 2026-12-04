"""Deterministic finite-state order model checked against an independent oracle.

This tests a model, not the Python gateway, adapter, a broker, or thread races.
It deliberately reports that scope so its case count cannot be mistaken for an
end-to-end reliability guarantee.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit

PENDING, OPEN, PARTIAL, FILLED, CANCELLED, FAILED, UNKNOWN = range(7)
ACK, PARTIAL_FILL, FILL, CANCEL, TIMEOUT, REJECT = range(6)


def oracle(state: int, event: int) -> int:
    """Reference transition specification, including late fills after cancel."""
    if event == ACK:
        return OPEN if state in (PENDING, UNKNOWN) else state
    if event == PARTIAL_FILL:
        return PARTIAL if state in (PENDING, OPEN, UNKNOWN) else state
    if event == FILL:
        return FILLED if state != FAILED else state
    if event == CANCEL:
        return CANCELLED if state in (PENDING, OPEN, PARTIAL, UNKNOWN) else state
    if event == TIMEOUT:
        return UNKNOWN if state in (PENDING, OPEN, PARTIAL) else state
    if event == REJECT:
        return FAILED if state in (PENDING, UNKNOWN) else state
    raise ValueError(event)


@njit(cache=True, nogil=True, inline="always")
def step(state: int, event: int) -> int:
    """Independently implemented transition reducer used by the simulator."""
    if event == 0:
        if state == 0 or state == 6:
            return 1
    elif event == 1:
        if state == 0 or state == 1 or state == 6:
            return 2
    elif event == 2:
        if state != 5:
            return 3
    elif event == 3:
        if state == 0 or state == 1 or state == 2 or state == 6:
            return 4
    elif event == 4:
        if state == 0 or state == 1 or state == 2:
            return 6
    elif event == 5:
        if state == 0 or state == 6:
            return 5
    return state


@njit(cache=True, nogil=True)
def simulate(count: int, mode: int, reference: np.ndarray) -> tuple[int, int, int]:
    seed = np.uint64(0x9E3779B97F4A7C15)
    errors = 0
    checksum = np.uint64(0)
    exercised = 0
    for case in range(count):
        seed ^= seed << np.uint64(13)
        seed ^= seed >> np.uint64(7)
        seed ^= seed << np.uint64(17)
        state = 0
        expected = 0
        for n in range(4):
            if mode == 1 and n == 1:
                event = 4
                exercised += 1
            elif mode == 2 and n < 2:
                event = (2 if n == 0 else 3) if (seed & np.uint64(1)) else (3 if n == 0 else 2)
                exercised += 1
            else:
                event = np.int64((seed >> np.uint64(n * 8)) % np.uint64(6))
            state = step(state, event)
            expected = reference[expected, event]
            errors += state != expected
        checksum += np.uint64(state + 1) * np.uint64((case & 255) + 1)
    return errors, int(checksum), exercised


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("lifecycle", "timeout", "race"), required=True)
    parser.add_argument("--count", type=int, required=True)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    reference = np.array([[oracle(s, e) for e in range(6)] for s in range(7)], dtype=np.int64)
    mode = {"lifecycle": 0, "timeout": 1, "race": 2}[args.mode]
    simulate(1, mode, reference)
    start = time.perf_counter()
    errors, checksum, exercised = simulate(args.count, mode, reference)
    elapsed = time.perf_counter() - start
    print(
        f"mode={args.mode} scope=standalone_model count={args.count} mismatches={errors} "
        f"exercised={exercised} checksum={checksum} elapsed_s={elapsed:.3f} "
        f"cases_per_s={args.count / elapsed:.0f}"
    )
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
