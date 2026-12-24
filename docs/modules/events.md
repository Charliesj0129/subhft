# events — Canonical Event Types

> **File**: `src/hft_platform/events.py`
> **Runtime Plane**: Cross-cutting (event bus payload)

## Overview

Defines the 5 core event types flowing through `RingBufferBus`: `TickEvent`, `BidAskEvent`, `LOBStatsEvent`, `FeatureUpdateEvent`, and `GapEvent`. All price fields use **scaled integers (x10000)**.

## Event Types

### TickEvent — Trade/Tick Updates

```python
@dataclass(slots=True, frozen=True)
class TickEvent:
    meta: MetaData              # seq, source_ts, local_ts, topic
    symbol: str
    price: int                  # Scaled x10000
    volume: int                 # Incremental volume
    total_volume: int = 0
    bid_side_total_vol: int = 0
    ask_side_total_vol: int = 0
    is_simtrade: bool = False
    is_odd_lot: bool = False
    trade_direction: int = 0    # +1=BUY, -1=SELL, 0=UNKNOWN
    trade_confidence: int = 0   # x1000: 1000=at-quote, 800=inside, 500=tick-rule, 0=unknown
    contract: ContractRef | None = None  # Optional structured identity (dual-write phase)
```

### BidAskEvent — L1/L5 Order Book Levels

```python
@dataclass(slots=True, frozen=True)
class BidAskEvent:
    meta: MetaData
    symbol: str
    bids: np.ndarray | list     # Shape (N,2): [[price, volume], ...] dtype int64
    asks: np.ndarray | list
    stats: BookStats | None = None
    fused_stats: FusedBookStats | None = None
    is_snapshot: bool = False
    contract: ContractRef | None = None
```

### LOBStatsEvent — Derived LOB Metrics

```python
@dataclass(slots=True, frozen=True)
class LOBStatsEvent:
    symbol: str
    ts: int
    imbalance: float            # Ratio [-1, 1]
    best_bid: int               # Scaled x10000
    best_ask: int               # Scaled x10000
    bid_depth: int
    ask_depth: int
    mid_price_x2: int | None    # best_bid + best_ask (computed in __post_init__ when None)
    spread_scaled: int | None   # best_ask - best_bid (computed in __post_init__ when None)
    normalizer_seq: int = 0     # MetaData.seq passthrough
    last_trades: object = None  # Backtest-only: trades in the elapsed interval (None in live)
    local_ts: int = 0           # Ingestion timestamp at the local process boundary
```

**Properties** (backward-compat; display/logging only, events.py:138-156):
- `mid_price` → `float` (`mid_price_x2 / 2.0`)
- `mid_price_float` → `float` (same value as `mid_price`)
- `mid_price_scaled` → `int` (`mid_price_x2 // 2`, truncated)
- `spread` → `float` (from `spread_scaled`)

### FeatureUpdateEvent — Feature Vector Updates

```python
@dataclass(slots=True)
class FeatureUpdateEvent:
    symbol: str
    ts: int                     # Source timestamp (ns)
    local_ts: int
    seq: int
    feature_set_id: str
    schema_version: int
    changed_mask: int           # Bitmask of changed features
    warmup_ready_mask: int      # Bitmask of ready features
    quality_flags: int
    feature_ids: tuple[str, ...]
    values: tuple[int | float, ...]
```

Methods: `get(feature_id)` returns the value at that feature's index, or `None` (events.py:175-182). `to_typed_frame()` lazily imports `hft_platform.feature.boundary` (events.py:184-187).

### GapEvent — Overflow Signal

```python
@dataclass(slots=True)
class GapEvent:
    missed_count: int
    first_missed_seq: int
    last_missed_seq: int
    ts: int                     # Nanoseconds from timebase
```

## Supporting Types

| Type | Fields | Usage |
|------|--------|-------|
| `MetaData` | `seq`, `source_ts`, `local_ts`, `topic` | Common event header (frozen, slots) |
| `TickMeta` | alias of `MetaData` | Backward-compatible alias (events.py:44) |
| `BookStats` | best_bid/ask, depths, `mid_price: float`, `spread: float`, `imbalance` | Backward-compat float stats |
| `FusedBookStats` | best_bid/ask, depths, `mid_price_x2: int`, `spread_scaled: int`, `imbalance` | Integer stats (hot path preferred) |

## Scaling Conventions

| Field | Scale | Hot-Path Tip |
|-------|-------|-------------|
| Prices (bid/ask/mid) | x10000 | Use `mid_price_x2` directly, divide by 2 only for display |
| `spread_scaled` | x10000 (already scaled) | Integer comparison, no conversion needed |
| `imbalance` | float [-1, 1] | Acceptable as bounded ratio |
| `trade_confidence` | x1000 | 1000=at-quote, 800=inside, 500=tick-rule |

## Dependencies

- `numpy` (ndarray for bid/ask arrays)
- `hft_platform.contracts.ref` (`ContractRef`, events.py:6); no other module-level `hft_platform` import
- Lazy import of `hft_platform.feature.boundary` inside `FeatureUpdateEvent.to_typed_frame()` (events.py:185)
