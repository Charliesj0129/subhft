# execution — Fill Processing & Position Tracking

> **Package**: `src/hft_platform/execution/`
> **Runtime Plane**: Execution
> **Hot-Path**: `PositionStore.on_fill()`

## Overview

Order execution, fill normalization, scaled-integer position accounting, reconciliation, and checkpointing. 11 files cover the execution lifecycle.

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `normalizer.py` | `ExecutionNormalizer`, `RawExecEvent` | Raw broker execution events → normalized execution events |
| `positions.py` | `Position`, `PositionStore` | Position accounting (scaled-integer PnL; `_fill_lock`) |
| `router.py` | `ExecutionRouter` | Inbound fill/order routing with dedup and DLQ |
| `reconciliation.py` | `ReconciliationService`, `PositionDiscrepancy` | Periodic broker vs local sync |
| `gateway.py` | `ExecutionGateway` | Monitoring wrapper around OrderAdapter (does not call `adapter.run()`) |
| `checkpoint.py` | `PositionCheckpointWriter` | Atomic position persistence (SHA-256 integrity) |
| `startup_recon.py` | `StartupPositionVerifier`, `RecoveryResult` | Crash recovery position verification |
| `fill_dlq.py` | `OrphanedFillDLQ` | Dead-letter queue for unresolved fills |
| `mtm.py` | `MarkToMarketCalculator`, `MtMSnapshot` | Unrealized PnL computation |
| `trigger_executor.py` | `TriggerExecutor`, `TriggerCondition` | Price-triggered order execution |
| `field_map.py` | `BrokerExecFieldMap`, `get_field_map` | Broker execution-field mapping (Shioaji, Fubon) |

## Position Tracking

When a fill has no realized PnL change, `PositionStore` recomputes the
portfolio total from live positions, recovery positions, and the evicted PnL
bank. Live position values are summed with `operator.attrgetter` and `map` to
avoid per-position Python tracing overhead under coverage, while preserving the
full recomputation needed by recovery and reconciliation. This remains O(n) per
such fill and O(n²) for a sequence that opens n distinct positions.

```python
store = PositionStore()
delta = store.on_fill(fill_event)  # Returns PositionDelta
store.mark_to_market(mid_prices)   # Portfolio unrealized PnL
store.snapshot_positions()         # Deep copy under fill lock
```

### PnL Calculation (Scaled Integer)

- **LONG close** (SELL): `PnL = (fill_price - avg_price) x close_qty x multiplier` (`positions.py:105`)
- **SHORT close** (BUY): `PnL = (avg_price - fill_price) x close_qty x multiplier` (`positions.py:103`)
- **Weighted avg price**: `new_avg = (2*total_val + net_qty) // (2*net_qty)` (rounding correction; `positions.py:133`)
- **Futures multipliers**: the runtime value comes from `metadata.contract_multiplier(symbol)` (`positions.py:614, 678, 698`). The source comment gives TMF=10, MXF=50, TXF=200 (`positions.py:101`, `mtm.py:230`).

### Concurrency (Rust tracker hook removed 2026-11-23)

- `_fill_lock` (`threading.Lock`, `positions.py:164`) serializes fill application. `snapshot_positions()` returns a deep copy under that lock (`positions.py:720-731`).
- `PositionStore.on_fill()` applies every fill through `_on_fill_python` (`positions.py:604`, called from `on_fill` at `positions.py:540`) inside `_fill_lock`. There is no alternate tracker path.

## Reconciliation

### Periodic Sync (`ReconciliationService`)
- Fetches broker positions → compares with local
- **Critical**: sign differs, or for stocks `|diff| > max(100, 10% of local qty)`; any futures lot discrepancy (`reconciliation.py:65-76`). Reduce-only is asserted at once. HALT follows after `HFT_RECON_CRITICAL_DEBOUNCE_OBSERVATIONS` consecutive critical observations (default 3; `reconciliation.py:218-219`).
- **Non-critical**: consecutive drift → reduce-only after 2 observations (`_noncritical_drift_streak >= 2`, `reconciliation.py:892`)
- **Failures**: exponential backoff with jitter (`_compute_backoff_delay`, `reconciliation.py:88`). HALT once consecutive failures reach `grace_failures` (default 10, `HFT_RECON_GRACE_FAILURES`; `reconciliation.py:27, 442`).

### Startup Recovery (`StartupPositionVerifier`)
- Source selection (`startup_recon.py:355-363`): `dual` when a checkpoint is valid (`ckpt_valid`) and the broker is reachable; `broker_only` when only the broker is reachable; `checkpoint_only` when only the checkpoint is valid; otherwise `empty` with `halted=True`.
- Dual-source merge: checkpoint + broker. Critical mismatches return `halted=True` (`startup_recon.py:601`); minor ones are auto-corrected (`auto_corrected` count). The exact auto-correct thresholds are NOT VERIFIED in this pass.
- Restores portfolio aggregates from the checkpoint (`peak_equity_scaled`, `total_realized_pnl_scaled`; `startup_recon.py:316-332`). Whether StormGuard reads any PnL is NOT VERIFIED.
- Identity check (`checkpoint_identity_mismatch`, `startup_recon.py:378`): a checkpoint whose `identity` differs from the running engine is not restored. The file is renamed to `<path>.foreign.<ns>` (`startup_recon.py:383`), and `startup_warnings_total{component="checkpoint_identity"}` increments (`startup_recon.py:397`). A checkpoint with no `identity` is restored once and stamped by the next write (`checkpoint.py:207-208`).

## Checkpoint

```python
writer = PositionCheckpointWriter(store, path=".runtime/position_checkpoint.json")
path = writer.write_checkpoint()  # Temp file, fsync, then rename (atomic)
```

- SHA-256 integrity hash (`checkpoint.py:210-213`)
- Includes portfolio aggregates: `peak_equity_scaled`, `total_realized_pnl_scaled` (`checkpoint.py:203-204`)
- Includes accumulated fees per position (`fees_scaled`, `checkpoint.py:178`)
- `identity` = `checkpoint_identity(broker_id, account_id, order_mode)` (`checkpoint.py:41`), set by bootstrap (`checkpoint.py:110-112`). The account is stored as a SHA-256 prefix (`checkpoint.py:53`), never the number.

## Integration safety rationale

Fill timestamps retain integer nanosecond precision so separate fills do not share a deduplication identity. Flat attributed positions retain accounting history; ambiguous account aliases must not be assigned to a strategy. Reconciliation does not infer a fill from a repeated broker snapshot, and a corrupt or incomparable snapshot cannot clear a hold. Startup recovery fences its position checks and writes against fill writers.

Legacy accountless or rounded-timestamp deduplication keys are treated as duplicates during migration; collisions can suppress a distinct fill. WAL fallback futures are retained through the shutdown deadline. Malformed DLQ records are preserved for operator recovery.

The orphan retry batches rotate the in-memory queue. Overflow-evicted fills are retained on disk for recovery, not automatically retried; removing the old disk record safely requires a durable identity ledger. As on main, resolved fills leave the queue before their position update finishes.
