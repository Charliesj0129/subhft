# gateway — CE-M2 Intent Routing Gateway

> **Package**: `src/hft_platform/gateway/`
> **Runtime Plane**: Decision/Execution boundary
> **Default**: disabled. `HFT_GATEWAY_ENABLED` defaults to `0` in `services/bootstrap.py:329` and `:1157`. `docker-compose.yml:61` and `docker-compose.prod.locked.yml` (lines 211, 457, 963, 1118) set the literal `HFT_GATEWAY_ENABLED=0`.
> The compose comment's reason for keeping it off (risk_queue consumer, reduce-only path) is NOT VERIFIED in this pass.

## Overview

Optional gateway: idempotency, exposure tracking, mode-based policy gating, and file-lock leader election for active/standby.

## Dispatch pipeline

Steps 1-3 as documented in the `service.py` docstring (lines 8-10); step 4's synchronous call is at line 5.

```
1. Dedup         IdempotencyStore.check_or_reserve(key)     (service.py:8)
2. Policy gate   GatewayPolicy.gate(intent, storm_state)    (service.py:9)
3. Exposure      ExposureStore.check_and_update(key, intent) (service.py:10)
4. Risk          RiskEngine.evaluate(intent), synchronous   (service.py:5)
5-7. Command create, broker dispatch, dedup commit: NOT VERIFIED in this pass
```

## Files

| File | Key Exports | Purpose |
|------|-------------|---------|
| `service.py` | `GatewayService` (line 74) | Orchestrator; leader-lease wiring at line 129-133 |
| `exposure.py` | `ExposureLimitError` (31), `ExposureKey` (36), `ExposureLimits` (85), `ExposureStore` (90) | Notional tracking per key |
| `dedup.py` | `IdempotencyRecord` (27), `IdempotencyStore` (36) | Dedup window with optional persistence |
| `policy.py` | `GatewayPolicyMode` (26), `GatewayPolicy` (41) | Mode gating |
| `channel.py` | `IntentEnvelope` (49), `TypedIntentEnvelope` (58), `TypedIntentView` (67), `IntentChannelProtocol` (89), `LocalIntentChannel` (100) | Intent queue with TTL and DLQ |
| `leader_lease.py` | `FileLeaderLease` (23) | fcntl `LOCK_EX` lease file (line 4, 11, 24) |

`TypedIntentFrame` is a type alias for an 18-element tuple (channel.py:26). `TypedIntentEnvelope` (channel.py:58) carries it as `payload` with `enqueued_ns` and `ack_token`; `TypedIntentView` (channel.py:67) is an attribute view over the frame.

## ExposureStore

- Thread lock: `threading.Lock` (exposure.py:118). The old "atomic CAS in ~200 ns" claim is removed (NOT VERIFIED).
- Capacity: `HFT_EXPOSURE_MAX_SYMBOLS`, default `10000` (exposure.py:111). At the cap, `ExposureLimitError` is raised (eviction rules: AGENTS.md laws; code path NOT VERIFIED).

- Per-order reservations are capped by `HFT_EXPOSURE_MAX_ORDERS` (default
  10,000); at capacity, new tracked reservations are rejected.
- Pending amend reservations track their command identity. An unknown or
  superseded command cannot release a newer reservation.
- Reservation age alone does not release exposure. Automatic fill/cancel
  release is not wired; reservations may therefore accumulate until capacity
  or a configured exposure limit blocks new orders. Restart recovery is not
  provided by this store.

## IdempotencyStore

- Window: `HFT_DEDUP_WINDOW_SIZE`, default `10000` (dedup.py:51).
- Persistence: `HFT_DEDUP_PERSIST_ENABLED`, default `"1"` (dedup.py:55).

## GatewayPolicy (mode FSM)

Docstring (policy.py:1-7):

| Mode | NEW / AMEND | CANCEL | FORCE_FLAT | Halt-exempt strategies |
|------|-------------|--------|------------|------------------------|
| NORMAL | allowed | allowed | allowed | n/a |
| DEGRADE | blocked | allowed | allowed | allowed |
| HALT | blocked | allowed | allowed | allowed |

- CANCEL in HALT is governed by `HFT_GATEWAY_HALT_CANCEL`, default `"1"` (policy.py:56).
- `HFT_GATEWAY_DEGRADE_ON_STORM`, default `"1"` (policy.py:57), controls NORMAL to DEGRADE on StormGuard STORM. Recovery path NOT VERIFIED.

## LocalIntentChannel

- `HFT_INTENT_CHANNEL_SIZE` default `4096` (channel.py:116).
- `HFT_INTENT_TTL_MS` default `500` (channel.py:117).
- `HFT_INTENT_DLQ_SIZE` default `1000` (channel.py:118).
- Expired envelopes go to the bounded DLQ (behavior per the class; NOT VERIFIED beyond the defaults).

## Leader lease (HA)

- `HFT_GATEWAY_HA_ENABLED`, default `"0"` (leader_lease.py:40; service.py:129).
- Lease path: `HFT_GATEWAY_LEADER_LEASE_PATH`, default `.state/gateway_leader.lock` (service.py:133).
- Single host only (leader_lease.py:4).
- `LOCK_NB` and "NOT_LEADER" rejection: NOT VERIFIED in this pass.

## Configuration

| Variable | Default | Source |
|----------|---------|--------|
| `HFT_GATEWAY_ENABLED` | `0` | services/bootstrap.py:329 |
| `HFT_EXPOSURE_MAX_SYMBOLS` | `10000` | exposure.py:111 |
| `HFT_EXPOSURE_MAX_ORDERS` | `10000` | exposure.py |
| `HFT_DEDUP_WINDOW_SIZE` | `10000` | dedup.py:51 |
| `HFT_DEDUP_PERSIST_ENABLED` | `1` | dedup.py:55 |
| `HFT_INTENT_CHANNEL_SIZE` | `4096` | channel.py:116 |
| `HFT_INTENT_TTL_MS` | `500` | channel.py:117 |
| `HFT_INTENT_DLQ_SIZE` | `1000` | channel.py:118 |
| `HFT_GATEWAY_HA_ENABLED` | `0` | leader_lease.py:40 |
| `HFT_GATEWAY_HALT_CANCEL` | `1` | policy.py:56 |
| `HFT_GATEWAY_DEGRADE_ON_STORM` | `1` | policy.py:57 |
| `HFT_GATEWAY_LEADER_LEASE_PATH` | `.state/gateway_leader.lock` | service.py:133 |

## Integration safety rationale

A reservation is not released merely because it aged: an order or amend may still be live at the broker. Negative or missing prices cannot reduce a reservation. A keyed release must not debit a different order. Duplicate requests cannot emit repeatable pending-slot feedback, and an ambiguous dispatch retains both exposure and deduplication state for reconciliation.
