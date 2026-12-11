#!/usr/bin/env python3
"""Bounded FIFO dedup model; synthetic integer identities, not the Python router.

The decision oracle uses block offsets independently of the simulated FIFO;
aggregate checks also use arithmetic over complete blocks.
No broker, persistence, normalization, or concurrent callback path is covered.
"""

import argparse
import time

import numpy as np
from numba import njit


@njit(nogil=True, inline="always")
def apply_identity(identity, present, fifo, state):
    """Return whether a bounded FIFO dedup window accepts an integer identity."""
    if present[identity]:
        return False
    cursor, used = state[0], state[1]
    if used == len(fifo):
        present[fifo[cursor]] = 0
    else:
        state[1] = used + 1
    fifo[cursor] = identity
    state[0] = (cursor + 1) % len(fifo)
    present[identity] = 1
    return True


@njit(nogil=True)
def simulate(count, mode):
    capacity = 10_000
    present = np.zeros(20_000, dtype=np.uint8)
    fifo = np.empty(capacity, dtype=np.int64)
    state = np.zeros(2, dtype=np.int64)
    accepted = 0
    duplicates = 0
    checksum = 0
    weighted_checksum = 0
    descending = 0
    previous_timestamp = -1
    decision_mismatches = 0
    for index in range(count):
        if mode == 0:
            block = index // 20_000
            offset = index % 20_000
            identity = (block % 2) * 10_000 + (offset if offset < 10_000 else 19_999 - offset)
        else:
            timestamp = index ^ 127
            if timestamp < previous_timestamp:
                descending += 1
            previous_timestamp = timestamp
            identity = timestamp % 16_384
        actual_accept = apply_identity(identity, present, fifo, state)
        expected_accept = mode != 0 or index % 20_000 < 10_000
        if actual_accept != expected_accept:
            decision_mismatches += 1
        if not actual_accept:
            duplicates += 1
        else:
            accepted += 1
            checksum += identity
            weighted_checksum += (index % (20_000 if mode == 0 else 128) + 1) * identity
    return accepted, duplicates, checksum, weighted_checksum, descending, decision_mismatches


def oracle(count, mode):
    if mode == "duplicates":
        blocks, remainder = divmod(count, 20_000)
        even_blocks = (blocks + 1) // 2
        odd_blocks = blocks // 2
        accepted = blocks * 10_000 + min(remainder, 10_000)
        checksum = even_blocks * 49_995_000 + odd_blocks * 149_995_000
        n = min(remainder, 10_000)
        checksum += n * (n - 1) // 2 + n * (blocks % 2) * 10_000

        def weighted(n, base):
            return n * (n - 1) * (2 * n - 1) // 6 + n * (n - 1) // 2 + base * n * (n + 1) // 2

        weight = even_blocks * weighted(10_000, 0) + odd_blocks * weighted(10_000, 10_000)
        weight += weighted(n, (blocks % 2) * 10_000)
        return accepted, count - accepted, checksum, weight, 0

    whole, tail = divmod(count, 16_384)
    checksum = whole * (16_384 * 16_383 // 2)
    checksum += sum(index ^ 127 for index in range(tail))
    period_weight = sum((index % 128 + 1) * (index ^ 127) for index in range(16_384))
    weight = whole * period_weight + sum((index % 128 + 1) * (index ^ 127) for index in range(tail))
    descending = (count // 128) * 127 + max(0, count % 128 - 1)
    return count, 0, checksum, weight, descending


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("duplicates", "out-of-order"), required=True)
    parser.add_argument("--count", type=int, required=True)
    args = parser.parse_args()
    if args.count < 0:
        parser.error("count must be nonnegative")
    mode = int(args.mode == "out-of-order")
    simulate(1, mode)
    expected = oracle(args.count, args.mode)
    start = time.perf_counter()
    actual = simulate(args.count, mode)
    elapsed = time.perf_counter() - start
    print(f"mode={args.mode} callbacks={args.count} elapsed_s={elapsed:.3f} callbacks_per_s={args.count / elapsed:.0f}")
    print(f"actual={actual[:5]} independent_oracle={expected} decision_mismatches={actual[5]}")
    if actual[:5] != expected or actual[5]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
