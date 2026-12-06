"""Check bounded checkpoint-plus-replay arithmetic against a separate oracle.

This is an in-memory model, not a durable journal or production recovery path.
Each of four fills can be the last committed event; every earlier prefix can
be the checkpoint. Inputs and intermediate results remain within int64.
"""

from __future__ import annotations

import argparse
import time

import numpy as np
from numba import njit
from unit05_simulator import oracle, step


@njit(nogil=True)
def run(count, seed):
    state = np.uint64(seed)
    mismatches = 0
    checks = 0
    events = np.empty((4, 3), dtype=np.int64)
    expected = np.empty((5, 4), dtype=np.int64)
    for _ in range(count):
        state_ref = (0, 0, 0, 0)
        for j in range(4):
            expected[0, j] = 0
        multiplier = (1, 10, 50, 200)[int((state >> np.uint64(40)) % np.uint64(4))]
        for i in range(4):
            state ^= state << np.uint64(13)
            state ^= state >> np.uint64(7)
            state ^= state << np.uint64(17)
            amount = int(state % np.uint64(5)) + 1
            events[i, 0] = amount if state & np.uint64(8) else -amount
            events[i, 1] = 900_000 + int((state >> np.uint64(8)) % np.uint64(200_001))
            events[i, 2] = int((state >> np.uint64(32)) % np.uint64(100))
            state_ref = oracle(*state_ref, events[i, 0], events[i, 1], events[i, 2], multiplier)
            for j in range(4):
                expected[i + 1, j] = state_ref[j]

        checkpoint = (0, 0, 0, 0)
        for boundary in range(5):
            replay = checkpoint
            for end in range(boundary, 5):
                checks += 1
                for j in range(4):
                    if replay[j] != expected[end, j]:
                        mismatches += 1
                        break
                if end < 4:
                    replay = step(*replay, events[end, 0], events[end, 1], events[end, 2], multiplier)
            if boundary < 4:
                checkpoint = step(
                    *checkpoint, events[boundary, 0], events[boundary, 1], events[boundary, 2], multiplier
                )
    return checks, mismatches, state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("count must be positive")
    run(1, np.uint64(5))
    start = time.perf_counter()
    checks, mismatches, state = run(args.count, np.uint64(5))
    print(
        f"sequences={args.count} checkpoint_replay_checks={checks} mismatches={mismatches} "
        f"seconds={time.perf_counter() - start:.3f} seed=5 final_rng_state={state}"
    )
    if mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
