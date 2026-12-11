# order — Order Adapter & Lifecycle

> **Package**: `src/hft_platform/order/`
> **Runtime Plane**: Execution
> **Hot-Path**: `OrderAdapter._api_queue` (asyncio.Queue, bounded by `HFT_API_QUEUE_MAX`, default 1024; adapter.py:433-435)

## Overview

Order dispatch and lifecycle: global rate limiting, API-call coalescing, global and per-strategy circuit breakers, shadow mode, phantom-order tracking, the dead-letter queue (DLQ), and a HALT cancel helper.

## Files

8 Python files, no `__init__.py` (`ls src/hft_platform/order`).

| File | Key Exports | Purpose |
|------|-------------|---------|
| `adapter.py` | `OrderAdapter` | Core dispatch; `_api_queue`; global `RateLimiter` (180 soft / 250 hard per 10 s, adapter.py:418) |
| `circuit_breaker.py` | `CircuitBreaker` (line 14), `StrategyCircuitBreakerManager` (line 66) | Global breaker and per-strategy breakers |
| `deadletter.py` | `DeadLetterQueue` (line 94), `BROKER_BACKPRESSURE` reason (line 60) | Failed-order DLQ; directory from `HFT_DLQ_DIR` |
| `shadow.py` | `ShadowOrderSink` (line 27) | Shadow-mode sink; reads `HFT_ORDER_SHADOW_MODE` (line 36) |
| `shadow_writer.py` | `ShadowOrderWriter` (line 31) | Writer used by the shadow sink |
| `explanation.py` | `OrderExplanation` (line 47), `OrderExplanationAssembler` (line 97) | Per-order explanation records |
| `broker_stall.py` | `BrokerStallTracker` (line 47) | Tracks sent, answered and abandoned broker calls, and silence time |
| `halt_canceller.py` | `cancel_all_live_orders(order_adapter, storm_guard) -> int` (line 31) | Enqueues CANCEL for live orders when StormGuard state is HALT (line 44) |

`halt_canceller.py` is not wired. No module under `src/hft_platform` imports it, and `cancel_all_live_orders` has no caller outside its own file (only `tests/unit/test_halt_canceller.py` and `tests/unit/test_order_coverage_gaps.py` call it). Whether the HALT path cancels orders by any other route is NOT VERIFIED.

## OrderAdapter

### Rate limiting
- Global: `RateLimiter(soft_cap=180, hard_cap=250, window_s=10)` (adapter.py:418).
- The adapter rejects only on HARD (`order/adapter.py:3512`, see core.md).
- The per-symbol limiter is `core/rate_limiter.py` (see core.md). Its wiring into this package is NOT VERIFIED.

### API coalescing
- `HFT_API_COALESCE_WINDOW_S`, default `0.005` (adapter.py:437). The older name `HFT_ORDER_COALESCE_MS` is absent from source.
- Coalesce key: `_coalesce_key` (adapter.py:4846).
- Urgent types (CANCEL among them) skip the window (adapter.py:4896-4899).

### Circuit breakers
- Global `CircuitBreaker` (circuit_breaker.py:14): `is_open()`, `record_success()`, `record_failure()` (lines 48-56).
- Per-strategy `StrategyCircuitBreakerManager` (circuit_breaker.py:66): `is_open(strategy_id)`, `record_success(strategy_id)`, `record_failure(strategy_id)` (lines 121-133).
- Defaults: `HFT_STRATEGY_CB_THRESHOLD` = 5 and `HFT_STRATEGY_CB_TIMEOUT_S` = 60 (circuit_breaker.py:86-87).

### Shadow mode
- `HFT_ORDER_SHADOW_MODE` defaults to `"0"` (shadow.py:36). When it is `"1"`, the shadow sink is enabled.
- `ShadowOrderSink` (shadow.py:27) writes through `ShadowOrderWriter` (shadow_writer.py:31).
- Where the interception sits in the dispatch path: NOT VERIFIED in this pass.

### Dead-letter queue
- `DeadLetterQueue` (deadletter.py:94), `add` (deadletter.py:135).
- Directory: `HFT_DLQ_DIR`, default `".dlq"` (deadletter.py:105, 112).
- Metric: `order_dlq_adds_total{reason}` (deadletter.py:127, 172).
- TTL and retry cadence: NOT VERIFIED in this pass.

## Phantom-order tracking

A mutating call (place or update) that times out has an unknown outcome. The broker may still have accepted it.

- `_phantom_order_keys: dict[str, tuple[float, str]]` (adapter.py:479). Cap `_phantom_order_max = 1000` (adapter.py:481). Whether the cap gates eviction is NOT VERIFIED.
- Eviction: `_evict_stale_phantom_records(max_age_s=3600.0)` (adapter.py:1294; called at adapter.py:1180 and 5345).
- Expired-entry retention: `_EXPIRED_PHANTOM_RETENTION_S = 4 * 3600.0` (adapter.py:40, used at 2175).
- A NEW-order timeout is an unknown outcome, not a rejection. The comment at adapter.py:1120 says not to inflate `order_reject_total` there. `order_outcome_unknown_total` is referenced in 2 source files.
- Late-booking names present in source: `_late_place_reporter`, `_bind_late_trade`, `_release_unsent_phantom`, `release_stale_phantom_pendings` (3 files), `resolve_phantom_fill` (2 files), metric `phantom_bound_total` (2 files). The outcome each one books: NOT VERIFIED beyond the names.

## Dispatch path

`OrderCommand` → `_api_queue` (bounded, adapter.py:434-435) → API worker (coalescing window, adapter.py:4846-4902).

The order of the remaining gates (rate limit, breakers, shadow, platform degrade, TCA stamp) is NOT VERIFIED as a sequence in this pass. The old 10-step list was removed.

## Configuration

| Variable | Default | Source |
|----------|---------|--------|
| `HFT_ORDER_SHADOW_MODE` | `0` | shadow.py:36 |
| `HFT_API_COALESCE_WINDOW_S` | `0.005` | adapter.py:437 |
| `HFT_API_TIMEOUT_S` | `3.0` | adapter.py:429 |
| `HFT_API_GUARD_TIMEOUT_S` | `0.005` | adapter.py:430 |
| `HFT_API_MAX_INFLIGHT` | `16` | adapter.py:431 |
| `HFT_API_QUEUE_MAX` | `1024` | adapter.py:433 |
| `HFT_LIVE_ORDERS_TTL_S` | `300` | adapter.py:379 |
| `HFT_CANCEL_INFLIGHT_TTL_S` | `30` | adapter.py:398 |
| `HFT_GATEWAY_ENABLED` | `0` | adapter.py:463 |
| `HFT_STRATEGY_CB_THRESHOLD` | `5` | circuit_breaker.py:86 |
| `HFT_STRATEGY_CB_TIMEOUT_S` | `60` | circuit_breaker.py:87 |
| `HFT_DLQ_DIR` | `.dlq` | deadletter.py:105, 112 |

## Alerts

- `BrokerPathMostlySilent` is defined in `config/monitoring/alerts/rules.yaml:337`. Its trigger thresholds are NOT VERIFIED.
- Broker back-pressure is a StormGuard input (`BROKER_BACKPRESSURE` appears in `deadletter.py`, `adapter.py`, and `risk/storm_guard.py`). Its trigger rule is NOT VERIFIED.

## Integration safety rationale

A rejected or failed NEW may already have reached the broker; its reservation and identity remain protected when the outcome is ambiguous. Repeated refusals must not release another order's pending slot. Market-order selection after exposure reservation requires special handling because its execution price is unbounded.
