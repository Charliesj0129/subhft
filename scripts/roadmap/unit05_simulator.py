"""Bounded, offline accounting simulator; never used to route real fills.

Each pseudo-random sequence starts flat and has four random fills.  Both
implementations use int64 and the generated bounds keep every intermediate well
within its range. This does not establish safety for arbitrary production input.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit


@njit(nogil=True)
def step(qty, avg, pnl, fees, side_qty, price, charge, multiplier):
    """Bounded candidate: signed fill quantity and all-in charge, x10000."""
    new_qty = qty + side_qty
    if qty == 0:
        avg = price
    elif (qty > 0) == (side_qty > 0):
        total = abs(qty) * avg + abs(side_qty) * price
        avg = (2 * total + abs(new_qty)) // (2 * abs(new_qty))
    else:
        closed = min(abs(qty), abs(side_qty))
        pnl += (price - avg) * closed * multiplier * (1 if qty > 0 else -1)
        if new_qty == 0:
            avg = 0
        elif (new_qty > 0) != (qty > 0):
            avg = price
    return new_qty, avg, pnl, fees + charge


@njit(nogil=True)
def oracle(qty, avg, pnl, fees, side_qty, price, charge, multiplier):
    """Independent branch formulation; quotient/remainder specifies rounding."""
    before = qty
    after = before + side_qty
    if before * side_qty < 0:
        closed = min(abs(before), abs(side_qty))
        if before > 0:
            pnl += (price - avg) * closed * multiplier
        else:
            pnl += (avg - price) * closed * multiplier
        if before * after <= 0:
            avg = price if after else 0
    else:
        numerator = abs(before) * avg + abs(side_qty) * price
        denominator = abs(after)
        quotient, remainder = divmod(numerator, denominator)
        avg = quotient + (1 if 2 * remainder >= denominator else 0)
    return after, avg, pnl, fees + charge


@njit(nogil=True)
def run(count, seed):
    state = np.uint64(seed)
    mismatches = 0
    transitions = 0
    for _ in range(count):
        actual = (0, 0, 0, 0)
        expected = (0, 0, 0, 0)
        multiplier = (1, 10, 50, 200)[int((state >> np.uint64(40)) % np.uint64(4))]
        for _ in range(4):
            state ^= state << np.uint64(13)
            state ^= state >> np.uint64(7)
            state ^= state << np.uint64(17)
            amount = int(state % np.uint64(5)) + 1
            signed = amount if state & np.uint64(8) else -amount
            price = 900_000 + int((state >> np.uint64(8)) % np.uint64(200_001))
            charge = int((state >> np.uint64(32)) % np.uint64(100))
            actual = step(*actual, signed, price, charge, multiplier)
            expected = oracle(*expected, signed, price, charge, multiplier)
            mismatches += actual != expected
            transitions += 1
    return mismatches, transitions, state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    run(1, np.uint64(5))
    started = time.perf_counter()
    mismatches, transitions, state = run(args.count, np.uint64(5))
    elapsed = time.perf_counter() - started
    print(
        f"sequences={args.count} transitions={transitions} mismatches={mismatches} "
        f"seconds={elapsed:.3f} sequences_per_second={args.count / elapsed:.0f} "
        f"seed=5 final_rng_state={state}"
    )
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
