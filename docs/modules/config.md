# config — Layered Configuration System

> **Package**: `src/hft_platform/config/`
> **Runtime Plane**: Control
> **Files**: 12 direct `.py` (no `__init__.py`)

## Overview

5-layer configuration merge with msgspec validation, symbol helpers, a setup wizard (`wizard.py`, `run_wizard()`), and SIGHUP risk-config reload (`risk/engine.py`).

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `loader.py` | `load_settings()` | Config load entry point (loader.py:181) |
| `schema.py` | `HftConfig`, `StrategyConfig` | msgspec config structs (schema.py:60, :25) |
| `symbols.py` | (module) | Symbol helpers; path resolver is `resolve_symbols_config_path` (`symbols_path.py:38`) |
| `wizard.py` | `run_wizard()` | Interactive setup wizard (wizard.py:156) |
| `_symbols_contracts.py`, `_symbols_expansion.py`, `_symbols_filters.py`, `_symbols_parsing.py`, `_symbols_types.py`, `calibration_profiles.py`, `symbols_path.py`, `universe_plan.py` | — | Supporting modules |

## 5-Layer Priority Chain

Layer order and precedence are NOT VERIFIED in this pass.

1. Base YAML    → config/base/main.yaml
2. Env YAML     → config/env/{mode}/main.yaml
3. settings     → config/settings.py (not read or printed by this doc pass)
4. Environment  → HFT_MODE, HFT_SYMBOLS, ...
5. CLI override → --mode, --symbols, ...

## Config Schema (msgspec)

`class HftConfig(msgspec.Struct, frozen=True)` is defined in `config/schema.py:60`. The field list and load-time validation behavior are NOT VERIFIED in this pass.

## Symbol DSL

No `SymbolDSL` class exists; symbol parsing is in `config/_symbols_parsing.py` and filters in `config/_symbols_filters.py`. The tag and product-type examples previously here are NOT VERIFIED.

## Hot-Reload

- SIGHUP reloads risk configuration in `risk/engine.py` (log message `Risk config reloaded via SIGHUP`, around line 420).
- `config/hot_reload.py` is absent.
- The file watched on reload and the `kill -SIGHUP` example were NOT VERIFIED in this pass.

## Key Config Files

| File | Purpose |
|------|---------|
| `config/base/main.yaml` | Base configuration |
| `config/strategies.yaml` | Strategy definitions |
| `config/base/strategy_limits.yaml` | Risk limits |
| `config/base/session_governor.yaml` | Session phase schedule |
| `config/base/brokers/shioaji.yaml` | Shioaji-specific config |
| `config/base/brokers/fubon.yaml` | Fubon-specific config |
| `config/env/sim/main.yaml` | Simulation overrides |
| `config/env/prod/main.yaml` | Production overrides |
