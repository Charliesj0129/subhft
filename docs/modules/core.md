# core — Platform Foundation Utilities

> **Package**: `src/hft_platform/core/`
> **Runtime Plane**: Infrastructure (cross-cutting)
> **Hot-Path**: `timebase.now_ns()`, `pricing.PriceCodec.scale()`

## Overview

Core utilities shared across all platform modules: timestamps, price scaling, instrument metadata, rate limiting, market calendar, session hooks, order-ID resolution, front-month selection, symbol classification, and retained background tasks.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `timebase.py` | `now_ns()`, `now_s()`, `monotonic_ns()`, `perf_ns()`, `coerce_ns()` | Centralized timestamp utilities (mandatory: never use `datetime.now()`) |
| `pricing.py` | `PriceCodec`, `FixedPriceScaleProvider`, `SymbolMetadataPriceScaleProvider` | Scaled-integer price conversion (x10000) |
| `instrument_registry.py` | `InstrumentRegistry`, `InstrumentProfile`, `FeeStructure`, `TradingHours` | Instrument metadata registry; profiles are frozen dataclasses; `max_instruments` defaults to 5000 |
| `rate_limiter.py` | `RateLimiter`, `PerSymbolRateLimiter` | Sliding-window rate limiting (soft/hard caps) |
| `market_calendar.py` | `MarketCalendar`, `get_calendar()` | Taiwan market calendar (TWSE/TAIFEX) with cross-midnight night session |
| `order_ids.py` | `OrderIdResolver` | Strategy/order ID mapping (handles Shioaji ordno mutation) |
| `session_hooks.py` | `SessionHookManager`, `SessionPhase` | Pre/post market session hooks (disabled by default) |
| `front_month.py` | `FrontMonth`, `front_month()`, `expected_front_delivery()`, `front_month_disagreement()` | Front-month selection from the delivery rule; reports disagreement with the broker's front month |
| `symbol_classifier.py` | `is_futures_symbol()` | TAIFEX futures/options symbol check |
| `background_tasks.py` | `spawn_retained()`, `retained_count()` | Keeps scheduled asyncio tasks referenced until they finish |

## Key APIs

### timebase

```python
from hft_platform.core.timebase import now_ns, monotonic_ns, coerce_ns

ts = now_ns()           # Wall-clock epoch nanoseconds (UTC)
dur = monotonic_ns()    # Monotonic for duration measurement
ns = coerce_ns(value)   # Auto-detect seconds/ms/us/ns magnitude
```

- `coerce_ns()` accepts `datetime`, `int`, `float`, or `None` (`None` returns 0 with a warning)
- Naive datetime assumes `HFT_TS_TZ` (default: `Asia/Taipei`; `HFT_TS_ASSUME_TZ` is the fallback variable name, `timebase.py:17`)
- `coerce_ns()` is pure Python (`timebase.py:48`); the Rust fast path was removed 2026-11-23.

### PriceCodec

```python
from hft_platform.core.pricing import PriceCodec, FixedPriceScaleProvider

codec = PriceCodec(provider=FixedPriceScaleProvider(scale=10_000))
scaled = codec.scale("2330", Decimal("600.5"))   # -> 6005000
price = codec.descale("2330", 6005000)            # -> 600.5
```

- Prefers `Decimal` input to avoid IEEE 754 precision loss
- `float` converted via `str` intermediate as safety measure

### InstrumentRegistry

```python
registry.register(profile, source="static")
profile = registry.get("TXFD6")
chain = registry.get_options_chain("TX", date(2026, 4, 15))
```

- Profiles are frozen dataclasses (`FeeStructure`, `TradingHours`, `InstrumentProfile`)
- Max `max_instruments` entries (default 5000, `instrument_registry.py:151`); at capacity, `register()` evicts expired profiles before raising (docstring, `instrument_registry.py:170`)
- `"static"` vs `"dynamic"` source tracking (`_sources`, `instrument_registry.py:153`)

### MarketCalendar

```python
cal = get_calendar()
cal.is_trading_day()                          # True/False
cal.is_trading_hours(product_type="future")   # Handles cross-midnight night session
```

- TAIFEX night session: 15:00 - next day 05:00 (cross-midnight aware); the 05:00 close instant is outside the session
- Windows are half-open `[open, close)`; `is_trading_hours(product_type="future")` uses 08:45–13:45 day and 15:00–05:00 night (`market_calendar.py:288`)
- Graceful degradation: weekday-only fallback if `exchange_calendars` is unavailable (`is_trading_day()`)
- LRU-cached session times (configurable via `HFT_CALENDAR_CACHE_SIZE`, default 32)

## Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `HFT_TS_TZ` | `Asia/Taipei` | Timezone for timestamp coercion |
| `HFT_MARKET_EXCHANGE` | `XTAI` | Exchange code for calendar |
| `HFT_CALENDAR_CACHE_SIZE` | `32` | LRU cache size for session times |
| `HFT_SESSION_HOOKS_ENABLED` | `0` | Enable session hook polling |
| `HFT_PER_SYMBOL_RATE_SOFT` | `30` | Per-symbol rate limit soft cap |
| `HFT_PER_SYMBOL_RATE_HARD` | `50` | Per-symbol rate limit hard cap |

## Gotchas

1. **`now_ns()` is wall-clock time** (`time.time_ns()`, `timebase.py:28-30`) — use `monotonic_ns()` (`timebase.py:38-40`) for elapsed durations
2. **Naive datetime silently reinterpreted** to `HFT_TS_TZ` — always use timezone-aware datetimes
3. **Per-symbol rate check**: SOFT logs a warning and returns SOFT (`core/rate_limiter.py:100-102`); HARD logs an error and returns HARD (`core/rate_limiter.py:96-98`). The order adapter rejects only on HARD (`order/adapter.py:3512`)
4. **Shioaji ordno mutation**: order ordno `"vA0G6"` becomes fill ordno `"vA0G671S"` (`order_ids.py:116-117`) — `OrderIdResolver` handles prefix-match fallback
5. **MarketCalendar cross-midnight**: 00:00-05:00 checks the previous day's trading status (`_is_futures_night_session`, `market_calendar.py:271`)

## Integration safety rationale

A symbol that cannot be recorded must not bypass its own rate limit. The per-symbol limiter tracks last activity in monotonic order.
