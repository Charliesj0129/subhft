# backtest — HftBacktest Integration

> **Package**: `src/hft_platform/backtest/`
> **Runtime Plane**: Research
> **Files**: 13 direct `.py` (incl. `__init__.py`)

## Overview

HftBacktest integration: JSONL to NPZ conversion, feed/elapse loops, equity tracking, and HTML tearsheet reporting.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `runner.py` | `HftBacktestRunner`, `HftBacktestConfig`, `HftBacktestRunResult` | Main backtest orchestrator |
| `adapter.py` | `HftBacktestAdapter`, `StrategyHbtAdapter` | HftBacktest library adapter |
| `equity.py` | `EquitySeries` | PnL and equity series |
| `convert.py` | `convert_jsonl_to_npz` | JSONL → NPZ data conversion |
| `reporting.py` | `HTMLReporter` | Report output |
| `_feed_loop.py`, `_elapse_loop.py`, `_hbt_utils.py`, `ch_data_source.py`, `maker_bridge.py`, `result.py`, `risk_evaluator.py` | — | Feed/elapse loops, ClickHouse data source, maker bridge, results, risk helpers |

## Usage

```bash
uv run hft backtest run --data <npz> [...]
```

## Data Pipeline

```
ClickHouse (ch_data_source.py) → JSONL → convert_jsonl_to_npz (convert.py)
  → HftBacktestRunner (runner.py) → EquitySeries (equity.py)
```

The ClickHouse → JSONL step is NOT VERIFIED in this pass.

## Latency Realism

- `backtest run` exposes `--latency-entry` and `--latency-resp` (order entry and response latency).
- Other guidance previously listed here (P95 assumptions, recorded assumptions, non-promotion rule) is NOT VERIFIED in this pass.
