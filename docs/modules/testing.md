# testing — Load & Fault Testing

> **Package**: `src/hft_platform/testing/`
> **Files**: 4 direct `.py` (incl. `__init__.py`, `__main__.py`)

## Overview

Load testing (synthetic tick/bid-ask generation) and shadow execution for system validation. No fault-injection module exists in source.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `load_generator.py` | `SyntheticTickGenerator` | Synthetic market data generation |
| `shadow_runner.py` | `run`, `ShadowResult`, `RecordingOrderAdapter` | Shadow execution (records intents) |

## SyntheticTickGenerator

Generates synthetic tick and bid/ask events (`make_tick()`, `make_bidask(levels=5)`) for performance testing. The stream API and constructor arguments are NOT VERIFIED in this pass.

## ShadowRunner

Shadow execution records hypothetical intents through `RecordingOrderAdapter`. The previously listed behaviors (mirrored event flow, signal-quality measurement) are NOT VERIFIED in this pass.
