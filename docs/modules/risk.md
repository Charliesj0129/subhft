# risk — Risk Engine & StormGuard

> **Package**: `src/hft_platform/risk/`
> **Runtime Plane**: Decision
> **Hot-Path**: `RiskEngine.evaluate()`, `FastGate`

## Overview

Synchronous validation chain with 5 validators, StormGuard FSM (circuit breaker), Greeks limit validation, and liquidity gate. Supports hot-reload via SIGHUP. The Rust validator was removed on 2026-11-23; the validators are Python only (`risk/validators.py`).

## Files (15)

| File | Key Exports | Purpose |
|------|-------------|---------|
| `engine.py` | `RiskEngine` | Synchronous validator chain orchestrator |
| `storm_guard.py` | `StormGuard` | NORMAL→WARM→HALT FSM (circuit breaker) |
| `validators.py` | `PriceBandValidator`, `MaxNotionalValidator`, `PositionLimitValidator`, `DailyLossLimitValidator`, `ExpiringContractValidator`, `PerSymbolNotionalValidator` | Core risk validators (6 classes) |
| `greeks_limit_validator.py` | `GreeksLimitValidator` | Options Greeks exposure limits |
| `liquidity_gate.py` | `LiquidityGate` | Spread/depth-based order rejection |
| `fast_gate.py` | `FastGate` | Numba-accelerated shared-memory risk check |
| `halt_flattener.py` | `HaltFlattener` | Auto-cancel and flatten on HALT |
| `drift_burst_detector.py` | `DriftBurstDetector` | Price drift detection for risk |
| `daily_loss_state.py` | `state_path`, `load`, `save`, `keep_unreadable` | Persist `DailyLossLimitValidator` state across a restart |
| `expiry.py` | `expiry_cutoff_passed`, `expiry_window_ns`, `monthly_delivery_date` | Last-trading-day facts for TAIFEX monthly futures |
| `kill_switch.py` | `activate`, `deactivate`, `is_active` | File-backed emergency halt latch |
| `loss_exit.py` | `LossExitController`, `OpenPosition`, `is_platform_exit` | Close positions the platform's own stops would otherwise freeze |
| `manual_latches.py` | `activate`, `release`, `active` | Durable latches that survive a restart and end on evidence |
| `position_sync.py` | `RiskPositionSyncer` | Broker position sync data holder for the risk engine |
| `stress_test.py` | `run_stress_test`, `ScenarioConfig`, `ScenarioResult` | Scenario-based portfolio stress test (Greeks-based P&L approximation) |

## RiskEngine

```python
engine = RiskEngine(validators=[...], storm_guard=sg)
decision = engine.evaluate(intent)  # Returns RiskDecision (synchronous)
command = engine.create_command(intent)  # Returns OrderCommand
```

### Validator Chain

| Validator | Check | Rejection Reason |
|-----------|-------|-----------------|
| `PriceBandValidator` | Price within band from reference | `PRICE_OUTSIDE_BAND` |
| `MaxNotionalValidator` | `price * qty * point value` <= `max_notional` (plain NTD); reducing orders exempt | `MAX_NOTIONAL_EXCEEDED` |
| `PerSymbolNotionalValidator` | Same, against `per_symbol_max_notional` or a `symbol_limits` override | `PER_SYMBOL_NOTIONAL_EXCEEDED` |
| `PositionLimitValidator` | Resulting position within `max_position_lots` (this also bounds order size) | `POSITION_LIMIT_EXCEEDED` |
| `DailyLossLimitValidator` | Daily realized PnL > loss limit | `DAILY_LOSS_LIMIT_EXCEEDED` |
| `GreeksLimitValidator` | Delta/gamma/vega within limits | `GREEKS_DELTA_LIMIT`, `GREEKS_GAMMA_LIMIT`, `GREEKS_VEGA_LIMIT`, `GREEKS_THETA_LIMIT` (`risk/greeks_limit_validator.py`) |

All validators return `(approved: bool, reason: str)`. Chain short-circuits on first rejection.

The point value comes from `SymbolMetadata.contract_multiplier` (TMF 10, MXF 50,
TXF 200); a symbol it does not know counts as 1. Prod caps both notional limits
at 1,000,000 NTD: one TMF lot passes, one TXF lot does not.

### What is in force, and what was refused

- At boot and after every SIGHUP reload the engine logs one
  `risk_thresholds_effective` line: notional caps, position lots, price caps,
  daily-loss limits in NTD, `loss_exit`, `expiry_guard` and StormGuard's
  thresholds after env overrides. Read it instead of the YAML.
- `price_band.active` in that line is `false`, with a `risk_price_band_inactive`
  warning, while no order book is wired to `PriceBandValidator`: an order far from
  the market is then bounded only by the price and notional caps.
- Every RiskEngine decision goes to `audit.risk_log`. OrderAdapter's own
  pre-dispatch refusals (platform reduce-only, circuit breaker, rate limit,
  HALT, idempotency) go there too, with `reason_code` prefixed `ADAPTER_`.
- Each engine start writes an `old_state = 'BOOT'` row to `audit.guardrail_log`
  before any latch is restored, so a restart shows up in the transition history.

### Hot-Reload

- Strategy limits hot-reloadable via SIGHUP
- Config: `config/base/strategy_limits.yaml`
- No restart required

## StormGuard FSM

```
NORMAL → WARM → STORM → HALT
  ↑                        │
  └────── manual rearm ────┘
```

| State | Behavior |
|-------|----------|
| NORMAL | All orders allowed |
| WARM | Warning logged, all orders allowed |
| STORM | DEGRADE mode (cancel-only via GatewayPolicy) |
| HALT | Block all new orders, trigger cancellation |

### Triggers

StormGuard grades platform health and reads no PnL (since 2026-10-23, B4a).
`update()` takes loop lag, order RTT and feed gap; together with component
failures and a crossed book they reach STORM at most. DriftBurst toxicity
reaches WARM (CAUTION) at most.

Order RTT reaches STORM only on repeated slow orders (since 2026-10-24, B4b):
`order_rtt_storm_count` (3) orders at or above `order_rtt_storm_us` within
`order_rtt_storm_window_s` (60 s), held until `order_rtt_storm_dwell_s`
(300 s) pass with none. One slow order, including a 3 s broker timeout, is
WARM.

HALT comes only from `trigger_halt()`:
- Daily loss hard limit (`DailyLossLimitValidator`, via `RiskEngine`)
- Kill switch, durable manual latches, session-lease loss

The durable latches end on evidence the engine checks: `daily_loss` at the
next 05:00 roll, `reconciliation_mismatch` after two clean reconciliations.
The kill switch and `daily_loss_unknown` need a person. The engine sets the
latter when it cannot tell today's loss: the saved state is unreadable or from
a later day than the clock names, or the wall clock stepped more than
`intraday_pnl.clock_jump_halt_s` (60 s by default). The saved loss is kept and
the trading day does not roll until the release. While the kill switch is set, `loss_exit` cancels
resting orders and closes positions when a recent reconciliation confirmed
them (`docs/runbooks/README.md#halt-and-re-arm`).
- Bus overflow cascade
- Reconciliation critical mismatch

Money is judged in one place: `DailyLossLimitValidator`, on the trading day's
net change.

### No Halt-Exempt Strategies
- No strategy opens a position during HALT or STORM (owner decision, 2026-12-26)
- `HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES` is ignored; setting it logs `halt_exempt_strategies_ignored`

## LiquidityGate

Rejects orders when market liquidity is insufficient:
- Spread > threshold → reject
- Depth < minimum → reject
- Prevents adverse selection in thin markets

## FastGate

Numba-accelerated shared-memory risk check:
- Uses `multiprocessing.shared_memory` for zero-copy
- `@njit`-compiled validation kernel
- Sub-microsecond latency for simple checks

## DailyLossLimitValidator

Stateful validator tracking cumulative realized PnL per strategy + platform-wide unrealized:

- **Reset boundary**: 05:00 Taiwan (UTC+8) = 21:00 UTC previous day
- **Intraday watermark** (opt-in via `intraday_pnl` config):
  - `soft_limit_ntd`: Soft block with cooldown recovery
  - `hard_limit_ntd`: Triggers HALT
  - Cooldown-guarded recovery via `soft_recovery_ntd` and `soft_limit_cooldown_s`

## DriftBurstDetector

Microstructure toxicity scoring based on Christensen, Oomen, Reno (2022):

- Test statistic: `T(t) = drift_estimate / sqrt(bpv_estimate)`
- BPV: bipower variation (jump-robust volatility estimate)
- Sigmoid toxicity score: `toxicity = 2 / (1 + exp(-|T| / threshold)) - 1`
- Pre-allocated arrays (Allocator Law compliant)
- Integrated with StormGuard via `update_with_lob()`; capped at WARM (CAUTION),
  so it never blocks an order on its own

## Configuration

| Variable | Default | Purpose |
|----------|---------|---------|
| `HFT_STORMGUARD_FEED_GAP_STORM_S` | `1.0` | Feed gap → STORM |
| `HFT_STORMGUARD_FEED_GAP_HALT_S` | `30` | Feed gap → HALT (deprecated alias) |
| `HFT_STORMGUARD_HALT_COOLDOWN_S` | `60` | HALT recovery cooldown |
| `HFT_STORMGUARD_STORM_COOLDOWN_S` | `30` | STORM recovery cooldown |
| `HFT_STORMGUARD_DE_ESCALATE_N` | `5` | Consecutive clears before de-escalation |
| `HFT_STORMGUARD_ORDER_RTT_STORM_COUNT` | `3` | Slow orders (>= `order_rtt_storm_us`) that make an order-RTT STORM |
| `HFT_STORMGUARD_ORDER_RTT_STORM_WINDOW_S` | `60` | Window those orders must fall within |
| `HFT_STORMGUARD_ORDER_RTT_STORM_DWELL_S` | `300` | Quiet time after the last slow order before the STORM ends |
| `HFT_RECON_LATCH_RELEASE_AFTER_CLEAN` | `2` | Consecutive clean reconciliations that end a `reconciliation_mismatch` latch |
| `HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES` | — | Retired: ignored, and logged as an error when set |
| `HFT_RISK_FAST_GATE` | `0` | Enable Numba FastGate (skipped for CANCEL, FORCE_FLAT and position-reducing orders) |
| `HFT_RISK_DLQ_TTL_S` | `30` | Risk DLQ entry TTL |

## Rejection Reasons

Python validators are the only risk path. A rejection returns a reason string from `risk/validators.py`, for example
`PRICE_ZERO_OR_NEG` (line 228), `PRICE_EXCEEDS_CAP(<symbol>)` (line 243), `PRICE_OUTSIDE_BAND` (line 266), or `MAX_NOTIONAL_EXCEEDED` (line 348).
## Integration safety rationale

Position and pending snapshots must be consistent before they establish a reduction exemption. Provider failures cannot prove a reduction; a position-reducing bypass must move toward flat without crossing it. A monotonic clock bounds stale-snapshot grace even if wall time jumps. Durable latch generations prevent an old release token from removing a newer stop. StormGuard performs safety callbacks before potentially slow metrics and audit publication, outside its state lock.
