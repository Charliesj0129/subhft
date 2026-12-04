"""Fuzz a declared numeric subset of packed events against a construction oracle.

The oracle labels each generated valid record and each single-field mutation.
This does not cover the complete Python event schemas or version compatibility.
"""

import argparse
from time import perf_counter

import numpy as np
from numba import njit

from hft_platform.hotpath import layout as lyt
from hft_platform.hotpath.unit02_schema import valid_packed_event


@njit(nogil=True)
def run_cases(count: int) -> tuple[int, int]:
    row = np.zeros(lyt.EVENT_WIDTH, dtype=np.int64)
    failures = 0
    state = np.uint64(0x9E3779B97F4A7C15)
    for i in range(count):
        state ^= state << np.uint64(13)
        state ^= state >> np.uint64(7)
        state ^= state << np.uint64(17)
        case = int(state % np.uint64(12))

        row[lyt.EV_KIND] = lyt.KIND_TICK if i & 1 else lyt.KIND_BIDASK
        row[lyt.EV_SYM] = int(state & np.uint64(0xFFFF))
        row[lyt.EV_EXCH_TS] = 1
        row[lyt.EV_LOCAL_TS] = 2
        row[lyt.EV_N_BID] = 1
        row[lyt.EV_N_ASK] = 1
        row[lyt.EV_BID_PX] = 1 + int(state & np.uint64(0xFFFF))
        row[lyt.EV_ASK_PX] = row[lyt.EV_BID_PX] + 1
        row[lyt.EV_BID_QTY] = 1
        row[lyt.EV_ASK_QTY] = 1
        row[lyt.EV_LAST_PX] = row[lyt.EV_BID_PX]
        row[lyt.EV_LAST_QTY] = 1
        if case == 1:
            row[lyt.EV_KIND] = 99
        elif case == 2:
            row[lyt.EV_SYM] = -1
        elif case == 3:
            row[lyt.EV_EXCH_TS] = -1
        elif case == 4:
            row[lyt.EV_LOCAL_TS] = -1
        elif case == 5:
            row[lyt.EV_KIND] = lyt.KIND_TICK
            row[lyt.EV_LAST_PX] = 0
        elif case == 6:
            row[lyt.EV_KIND] = lyt.KIND_TICK
            row[lyt.EV_LAST_QTY] = -1
        elif case == 7:
            row[lyt.EV_KIND] = lyt.KIND_BIDASK
            row[lyt.EV_N_BID] = 6
        elif case == 8:
            row[lyt.EV_KIND] = lyt.KIND_BIDASK
            row[lyt.EV_N_ASK] = -1
        elif case == 9:
            row[lyt.EV_KIND] = lyt.KIND_BIDASK
            row[lyt.EV_BID_PX] = 0
        elif case == 10:
            row[lyt.EV_KIND] = lyt.KIND_BIDASK
            row[lyt.EV_ASK_QTY] = -1
        elif case == 11:
            row[lyt.EV_KIND] = lyt.KIND_BIDASK
            row[lyt.EV_ASK_PX] = -1
        expected = case == 0
        if valid_packed_event(row) != expected:
            failures += 1
    return count, failures


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=1_000_000_000)
    args = parser.parse_args()
    if args.cases <= 0:
        parser.error("cases must be positive")
    run_cases(1)
    start = perf_counter()
    count, failures = run_cases(args.cases)
    print(f"cases={count} mismatches={failures} seconds={perf_counter() - start:.3f}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
