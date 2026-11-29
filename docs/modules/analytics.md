# analytics — ClickHouse Analytical Queries

> **Package**: `src/hft_platform/analytics/`
> **Files**: 2 direct `.py` (incl. `__init__.py`)

## Overview

Pre-built ClickHouse analytical queries for market data analysis.

## File

| File | Key Exports | Purpose |
|------|-------------|---------|
| `queries.py` | `query_daily_pnl`, `query_slippage_distribution`, `query_fill_quality`, `query_liquidity_gate_stats` | Canned ClickHouse queries (each takes `ch_client`, `date_str`) |

## Query Functions

- `query_daily_pnl` — daily PnL
- `query_slippage_distribution` — slippage distribution
- `query_fill_quality` — fill quality
- `query_liquidity_gate_stats` — liquidity gate statistics
