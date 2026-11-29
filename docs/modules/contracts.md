# contracts — Inter-Module Data Contracts

> **Package**: `src/hft_platform/contracts/`
> **Runtime Plane**: Cross-cutting (foundation layer)
> **Depended on by**: NOT VERIFIED (no consumer count taken in this pass)

## Overview

Domain-driven data contracts defining the command/event boundaries between strategy, risk, and execution planes. All prices use **scaled integers (x10000)**.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `types.py` | `ScaledPrice`, `ScaledPnl`, `ScaledFee`, `PLATFORM_SCALE` | Branded NewType aliases for compile-time type safety |
| `strategy.py` | `Side`, `TIF`, `IntentType`, `StormGuardState`, `OrderIntent`, `RiskDecision`, `RiskFeedback`, `OrderCommand` | Trading intent and risk decision contracts |
| `execution.py` | `OrderStatus`, `OrderEvent`, `FillEvent`, `PositionDelta` | Execution event contracts |
| `alpha.py` | `AlphaManifest`, `Scorecard`, `AlphaStatus`, `AlphaTier`, `edge_metric_semantics` | Alpha manifest and scorecard types |
| `constants.py` | `MANUAL_STRATEGY_ID` | Shared constant (`"MANUAL"`) |
| `data_ul.py` | `DataUL`, `coerce_data_ul`, `validate_meta_ul`, `infer_data_ul`, `audit_claimed_ul` | Data UL tier enum and required-field checks |
| `family_resolver.py` | `ContractFamilyResolver`, `FamilyBindingChanged`, `build_snapshot_from_calendar` | Contract family binding; snapshot swap on rollover/refresh |
| `maker_actions.py` | `PostQuote`, `CancelQuote`, `Hold` | Maker action value types |
| `ref.py` | `ContractRef`, `FutureRef`, `OptionRef`, `StockRef`, `ContractFamily`, `ContractResolver`, `ImmutableContractSnapshot` | Structured contract identity; `ContractRef` is the union of `FutureRef`, `OptionRef`, and `StockRef` |

## Data Flow

```
Strategy → OrderIntent → (Risk) → RiskDecision → OrderCommand → (Broker) → FillEvent → PositionDelta
```

## Key Contracts

### OrderIntent (Strategy → Risk)

```python
@dataclass(slots=True)
class OrderIntent:
    intent_id: int
    strategy_id: str
    symbol: str
    intent_type: IntentType    # NEW=0, AMEND=1, CANCEL=2, FORCE_FLAT=3
    side: Side                 # BUY=0, SELL=1
    price: int                 # Fixed point (x10000)
    qty: int
    tif: TIF = TIF.LIMIT       # LIMIT=0, IOC=1, FOK=2, ROD=3
    target_order_id: Optional[str] = None  # For AMEND/CANCEL
    timestamp_ns: int = 0
    source_ts_ns: int = 0
    reason: str = ""
    trace_id: str = ""         # OpenTelemetry trace ID
    idempotency_key: str = ""  # Caller-supplied dedup key; empty = no dedup
    ttl_ns: int = 0            # Expiry in ns from enqueue; 0 = no expiry
    decision_mid: int = 0      # DEPRECATED: use decision_price (see Gotchas)
```

### FillEvent (Broker → Execution)

```python
@dataclass(slots=True)
class FillEvent:
    fill_id: str               # Broker deal ID
    account_id: str            # Broker account ID
    order_id: str
    strategy_id: str
    symbol: str
    side: Side
    qty: int
    price: int                 # Fixed-point (x10000)
    fee: int                   # Fixed-point (x10000) NTD; all-in = commission + tax
    tax: int                   # Fixed-point (x10000); already included in fee (informational)
    ingest_ts_ns: int          # Platform receive time
    match_ts_ns: int           # Broker match time
    decision_price: int        # TCA passthrough (LOB mid at signal time)
    arrival_price: int         # TCA passthrough (price at submit time)
```

### PositionDelta (Execution → Risk/UI)

```python
@dataclass(slots=True)
class PositionDelta:
    account_id: str
    strategy_id: str
    symbol: str
    net_qty: int
    avg_price: int             # Scaled x10000
    realized_pnl: int          # Scaled x10000
    unrealized_pnl: int        # Scaled x10000
    delta_source: str          # "FILL", "RECONCILE", "MARK"
```

## Enums

| Enum | Values | Usage |
|------|--------|-------|
| `Side` | BUY=0, SELL=1 | Order direction |
| `TIF` | LIMIT=0, IOC=1, FOK=2, ROD=3 | Time-in-force |
| `IntentType` | NEW=0, AMEND=1, CANCEL=2, FORCE_FLAT=3 | Order lifecycle |
| `StormGuardState` | NORMAL=0, WARM=1, STORM=2, HALT=3 | Circuit breaker FSM |
| `OrderStatus` | PENDING_SUBMIT=0..FAILED=5 | Order lifecycle status |

## Precision Convention

- `PLATFORM_SCALE = 10_000`
- Example: 100.50 NTD → `1_005_000` (int)
- All `price`, `fee`, `tax`, `pnl` fields are scaled integers
- `ScaledPrice`, `ScaledPnl`, `ScaledFee` are zero-cost NewTypes (erased at runtime)

## Gotchas

1. **`OrderIntent.decision_mid` is deprecated** (`strategy.py:62`) — use `decision_price` (on `OrderCommand` and `FillEvent`) for TCA
2. **`RiskFeedback` is frozen** (`strategy.py:99`) — immutable
3. **Two timestamp fields** on events: `ingest_ts_ns` (platform receive) vs `broker_ts_ns` (`OrderEvent`, `execution.py:33`) / `match_ts_ns` (`FillEvent`, broker time) for latency analysis
4. **Most contract dataclasses use `slots=True`**. `alpha.py` (lines 142, 297) and `maker_actions.py` (lines 8, 15, 20) use `@dataclass(frozen=True)` without slots
