"""p5_notional's overflow test without divisions decides exactly as the division form it replaced."""

from __future__ import annotations

import numpy as np
import pytest

from hft_platform.hotpath import risk

pytestmark = pytest.mark.timeout(func_only=True)

MAX = risk.INT64_MAX


def division_form(mult, max_notional, per_sym, price, qty):
    """p5_notional as it was written before mul_overflows, in exact Python integers."""
    if mult <= 0:
        return risk.R_MULT_UNAVAILABLE, 0, 0, 0
    if price > MAX // mult or price * mult > MAX // qty:
        return risk.R_OVERFLOW, 0, 0, 1
    notional = price * qty * mult
    if notional > max_notional:
        return risk.R_MAX_NOTIONAL, notional, max_notional, 0
    if notional > per_sym:
        return risk.R_PER_SYMBOL_NOTIONAL, notional, per_sym, 0
    return risk.R_OK, 0, 0, 0


def cases(rng, n):
    """Log-uniform positive price, qty and mult over int64, plus each side of both overflow edges."""
    for _ in range(n):
        price, qty, mult = (min(MAX, max(1, int(2.0 ** rng.uniform(0, 63)))) for _ in range(3))
        edge = rng.random()
        if edge < 0.05:
            mult = int(rng.integers(-2, 1))
        elif edge < 0.35:
            price = min(MAX, max(1, MAX // mult + int(rng.integers(-1, 2))))
            if rng.random() < 0.5 and price <= MAX // mult:
                qty = min(MAX, max(1, MAX // (price * mult) + int(rng.integers(-1, 2))))
        caps = (min(MAX, int(2.0 ** rng.uniform(0, 63))) for _ in range(2))
        yield (mult, *caps, price, qty)


def test_notional_overflow_matches_division_form(compiled_kernels):
    rng = np.random.default_rng(11)
    ctl = np.zeros(risk.K_WIDTH, dtype=np.int64)
    seen = set()
    for mult, max_notional, per_sym, price, qty in cases(rng, 20_000):
        before = int(ctl[risk.K_P5_OVERFLOW_REJECTS])
        code, aux0, aux1 = risk.p5_notional(ctl, mult, max_notional, per_sym, price, qty)
        got = (int(code), int(aux0), int(aux1), int(ctl[risk.K_P5_OVERFLOW_REJECTS]) - before)
        assert got == division_form(mult, max_notional, per_sym, price, qty), (price, qty, mult)
        seen.add(got[0])
    assert seen == {
        risk.R_OK,
        risk.R_MULT_UNAVAILABLE,
        risk.R_OVERFLOW,
        risk.R_MAX_NOTIONAL,
        risk.R_PER_SYMBOL_NOTIONAL,
    }
