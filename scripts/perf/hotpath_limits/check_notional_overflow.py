"""Random differential check of risk.p5_notional against the division form it replaced.

Draws (price, qty, mult) with price, qty >= 1 and mult from -2 to huge, log-uniform over the
whole int64 range plus values on each side of every overflow edge, and compares the compiled
p5_notional code, aux0, aux1 and overflow counter with the old arithmetic evaluated exactly in
Python integers. Usage: python check_notional_overflow.py --src <tree>/src [--n 300000]
"""

from __future__ import annotations

import argparse
import sys

import numpy as np

MAX = (1 << 63) - 1


def reference(mult, max_notional, per_sym, price, qty):
    if mult <= 0:
        return 39, 0, 0, 0
    if price > MAX // mult or price * mult > MAX // qty:
        return 31, 0, 0, 1
    notional = price * qty * mult
    if notional > max_notional:
        return 7, notional, max_notional, 0
    if notional > per_sym:
        return 8, notional, per_sym, 0
    return 0, 0, 0, 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--n", type=int, default=300_000)
    args = ap.parse_args()
    sys.path.insert(0, args.src)
    from numba import njit

    from hft_platform.hotpath import risk as R

    @njit(cache=False)
    def run(ctl, mult, mx, ps, price, qty, out):
        for i in range(price.shape[0]):
            before = ctl[R.K_P5_OVERFLOW_REJECTS]
            c, a0, a1 = R.p5_notional(ctl, mult[i], mx[i], ps[i], price[i], qty[i])
            out[i, 0] = c
            out[i, 1] = a0
            out[i, 2] = a1
            out[i, 3] = ctl[R.K_P5_OVERFLOW_REJECTS] - before

    rng = np.random.default_rng(11)
    n = args.n

    def logu(lo, size):
        e = rng.uniform(0, 63, size)
        return np.clip(np.floor(2.0**e), lo, MAX).astype(np.int64)

    price = logu(1, n)
    qty = logu(1, n)
    mult = logu(1, n)
    mult[: n // 20] = rng.integers(-2, 1, n // 20)
    # exact edges: price*mult and price*mult*qty at MAX//b and MAX//b + 1
    k = n // 4
    for i in range(n // 10, n // 10 + k):
        b = int(mult[i]) if mult[i] > 0 else 1
        mult[i] = b
        price[i] = min(MAX, max(1, MAX // b + int(rng.integers(-1, 2))))
        if rng.random() < 0.5 and price[i] <= MAX // b:
            pm = int(price[i]) * b
            qty[i] = min(MAX, max(1, MAX // pm + int(rng.integers(-1, 2))))
    mx = logu(0, n)
    ps = logu(0, n)
    ctl = np.zeros(R.K_WIDTH, dtype=np.int64)
    out = np.zeros((n, 4), dtype=np.int64)
    run(ctl, mult, mx, ps, price, qty, out)
    bad = 0
    counts: dict[int, int] = {}
    for i in range(n):
        ref = reference(int(mult[i]), int(mx[i]), int(ps[i]), int(price[i]), int(qty[i]))
        got = tuple(int(x) for x in out[i])
        counts[ref[0]] = counts.get(ref[0], 0) + 1
        if ref != got:
            bad += 1
            if bad < 5:
                print("MISMATCH", int(price[i]), int(qty[i]), int(mult[i]), ref, got)
    print({"n": n, "mismatches": bad, "codes": counts})


if __name__ == "__main__":
    main()
