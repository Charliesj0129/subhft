"""Compiled Black-76 Greeks for one contract or a batch; nothing in the service calls it yet.

Parity contract: options/greeks.py compute_greeks, including its expired, zero-volatility and non-positive price
branches. The normal distribution comes from its density times a polynomial for the Mills ratio, with the density at d2
taken from F n(d1) = K n(d2), so a contract costs one logarithm and two exponentials; results agree with the scipy
reference to rounding, not bit for bit.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import LEAF

G_DELTA = 0
G_GAMMA = 1
G_THETA = 2
G_VEGA = 3
G_RHO = 4
GREEKS_WIDTH = 5

IN_FUTURE = 0
IN_STRIKE = 1
IN_YEARS = 2
IN_VOL = 3
IN_RATE = 4
IN_CALL = 5
IN_WIDTH = 6

INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


MILLS_SHIFT = 3.0
MILLS = (
    1.8275417922604746,
    -1.2767059470481916,
    0.5765689205835717,
    -0.11847083517430354,
    -0.02622651928355726,
    0.017477769752962048,
    0.0025758044499454512,
    -0.002621506090272874,
    -0.0006432235697957366,
    0.0003870246968233459,
    0.00019788337981481162,
    -3.325366387798566e-05,
    -5.265582963147609e-05,
    -8.72270975378342e-06,
    1.0350127558922396e-05,
    5.570006760535761e-06,
    -1.1798940249718734e-06,
    -1.4858611393719906e-06,
    3.37488017976284e-08,
    1.8011778593063355e-07,
)
"""(x + MILLS_SHIFT) * N(-x) / n(x) for x >= 0 as a polynomial in t = (x - MILLS_SHIFT) / (x + MILLS_SHIFT).

Chebyshev interpolation of scipy.special.erfcx in t, degree 19; relative error below 1e-13 over the whole half line.
"""

CONTRACT: dict[str, Any] = {**LEAF, "fastmath": {"contract"}}


@njit(**CONTRACT, inline="always")
def upper_tail(x, density):
    """N(-x) for x >= 0 given the density n(x), in four interleaved Horner chains so the steps overlap."""
    t = (x - MILLS_SHIFT) / (x + MILLS_SHIFT)
    t2 = t * t
    t4 = t2 * t2
    a, b, c, d = MILLS[16], MILLS[17], MILLS[18], MILLS[19]
    a = a * t4 + MILLS[12]
    b = b * t4 + MILLS[13]
    c = c * t4 + MILLS[14]
    d = d * t4 + MILLS[15]
    a = a * t4 + MILLS[8]
    b = b * t4 + MILLS[9]
    c = c * t4 + MILLS[10]
    d = d * t4 + MILLS[11]
    a = a * t4 + MILLS[4]
    b = b * t4 + MILLS[5]
    c = c * t4 + MILLS[6]
    d = d * t4 + MILLS[7]
    a = a * t4 + MILLS[0]
    b = b * t4 + MILLS[1]
    c = c * t4 + MILLS[2]
    d = d * t4 + MILLS[3]
    return density * ((a + b * t) + (c + d * t) * t2) / (x + MILLS_SHIFT)


@njit(**CONTRACT)
def greeks_one(row, out):
    """row is [F, K, T, sigma, r, 1.0 for a call or 0.0 for a put]; out receives delta, gamma, theta, vega, rho."""
    f = row[IN_FUTURE]
    k = row[IN_STRIKE]
    t = row[IN_YEARS]
    sigma = row[IN_VOL]
    r = row[IN_RATE]
    call = row[IN_CALL] != 0.0
    disc = math.exp(-r * t)
    out[G_GAMMA] = 0.0
    out[G_THETA] = 0.0
    out[G_VEGA] = 0.0
    out[G_RHO] = 0.0
    if t <= 0.0 or sigma <= 0.0:
        if call:
            out[G_DELTA] = disc if f > k else 0.0
        else:
            out[G_DELTA] = -disc if f < k else 0.0
        return
    if f <= 0.0 or k <= 0.0:
        out[G_DELTA] = 0.0
        return
    sqrt_t = math.sqrt(t)
    vol = sigma * sqrt_t
    d1 = (math.log(f / k) + 0.5 * sigma * sigma * t) / vol
    density = INV_SQRT_2PI * math.exp(-0.5 * d1 * d1)
    d2 = d1 - vol
    tail1 = upper_tail(abs(d1), density)
    tail2 = upper_tail(abs(d2), density * f / k)
    up1, down1 = (1.0 - tail1, tail1) if d1 >= 0.0 else (tail1, 1.0 - tail1)
    up2, down2 = (1.0 - tail2, tail2) if d2 >= 0.0 else (tail2, 1.0 - tail2)
    if call:
        delta = up1
        forward_value = f * up1 - k * up2
    else:
        delta = -down1
        forward_value = k * down2 - f * down1
    value = disc * forward_value
    decay = disc * f * density * sigma / (2.0 * sqrt_t)
    out[G_DELTA] = disc * delta
    out[G_GAMMA] = disc * density / (f * vol)
    out[G_THETA] = -(decay - r * value) / 365.0
    out[G_VEGA] = f * disc * density * sqrt_t * 0.01
    out[G_RHO] = -t * value * 0.01


@njit(**LEAF)
def greeks_batch(rows, out):
    for i in range(rows.shape[0]):
        greeks_one(rows[i], out[i])


def compute(future: float, strike: float, years: float, sigma: float, rate: float, cp: str) -> tuple[float, ...]:
    """(delta, gamma, theta, vega, rho) with compute_greeks' arguments; raises ValueError for an unknown cp."""
    if cp not in ("C", "P"):
        raise ValueError(f"cp must be 'C' or 'P', got {cp!r}")
    return _compute(future, strike, years, sigma, rate, 1.0 if cp == "C" else 0.0)


@njit(cache=True)
def _compute(f, k, t, sigma, r, call):
    out = np.empty(GREEKS_WIDTH)
    greeks_one(np.array([f, k, t, sigma, r, call]), out)
    return out[0], out[1], out[2], out[3], out[4]
