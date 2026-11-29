# options — Greeks & Pricing

> **Package**: `src/hft_platform/options/`
> **Files**: 4 (`__init__.py` plus three modules; `ls src/hft_platform/options`)

## Overview

Black-76 pricing and implied-volatility solving, closed-form Greeks with portfolio aggregation, and a grid-based implied-volatility surface. Black-76 is the futures-options model (TXO); the package does not use Black-Scholes.

Float exception: the module docstrings cite "Architecture Governance Rule 25 `11" (options/greeks.py:3, pricing.py:3, __init__.py:3). Prices here are floats in index points, not scaled ints. This is offline analytics, not the order path.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `pricing.py` | `black76_price(F, K, T, sigma, r, cp)` (line 20), `solve_iv(...)` (line 77), `_vega_b76` (line 60) | Black-76 price and implied-volatility solve |
| `greeks.py` | `compute_greeks` (line 51), `portfolio_greeks` (line 132), `GreeksResult` (line 21), `PositionGreeks` (line 32), `AggregatedGreeks` (line 41) | Greeks per option and across a portfolio |
| `surface.py` | `VolSurface` (line 18): `update` (37), `get_iv` (51), `snapshot` (81), `skew_pctl25` (85), `butterfly_pctl25` (99) | IV grid keyed by expiry and strike |

`cp` is `"C"` or `"P"`. `T` is in years.

NOT VERIFIED in this pass: the Newton-Raphson and Brent details of `solve_iv`, its exact signature, the Greeks units (theta per day, vega per 1% vol), and the spline rules of `VolSurface`.

## Usage

```python
from hft_platform.options.greeks import compute_greeks

greeks = compute_greeks(F=19500.0, K=19000.0, T=30 / 365, sigma=0.20, r=0.01, cp="C")
```

## Used by

- `risk/stress_test.py` references the package.
- `risk/greeks_limit_validator.py` imports `AggregatedGreeks` (line 9).
- No other module under `src/hft_platform` imports the package (import grep: 4 files, all inside options/ or risk/).
- No service passes a greeks provider: `services/` contains no "greeks" text (grep count 0). So the Greeks limit check is not wired in the running services. How `RiskEngine` handles a missing provider is NOT VERIFIED.
- The monitor has no Greeks panel (grep of `src/hft_platform/monitor` for "Greeks" finds none).
