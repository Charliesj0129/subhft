"""Exhaustively compare the local worst-fill kernel to subset enumeration."""

import time

from numba import njit

from hft_platform.hotpath.risk import R_OK, worst_fill_position


@njit(nogil=True)
def exhaustive():
    cases = mismatches = 0
    for net in range(-3, 4):
        for encoded in range(8**6):
            x = encoded
            buys = sells = 0
            orders = [0, 0, 0, 0, 0, 0]
            for j in range(6):
                choice = x % 8
                x //= 8
                qty = choice % 4 + 1
                orders[j] = qty if choice < 4 else -qty
                if orders[j] > 0:
                    buys += orders[j]
                else:
                    sells -= orders[j]
            code, result = worst_fill_position(net, buys, sells)
            oracle = 0
            for mask in range(64):
                filled = net
                for j in range(6):
                    if mask & (1 << j):
                        filled += orders[j]
                oracle = max(oracle, abs(filled))
            mismatches += code != R_OK or result != oracle
            cases += 1
    return cases, mismatches


def main():
    worst_fill_position(0, 1, 1)
    start = time.perf_counter()
    cases, mismatches = exhaustive()
    elapsed = time.perf_counter() - start
    print(f"cases={cases} fill_subsets_per_case=64 mismatches={mismatches} elapsed_s={elapsed:.3f}")
    if cases != 7 * 8**6 or mismatches:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
