# Pipeline Chains — End-to-End Data Flow

> **Date**: 2026-04-06
> **Scope**: Runtime trading system data flow, traced from source code
> **Companion**: [modules/](../modules/README.md) (module index and per-module docs)

This document traces each runtime pipeline chain end-to-end, identifying exact function call sites, data type transformations, queue boundaries, thread crossings, and backpressure behavior.

`risk/admission.py` owns the shared pending-exposure admission used by the risk,
gateway and order/execution paths when `HFT_PENDING_LEDGER=enforce`. Its Python
backend is `risk/pending_exposure.py`. Before starting order services,
`HFTSystem.run` checks that every participant shares the same owner and starts
a per-boot [admission journal](../modules/pending-exposure-ledger.md).
The compiled `hotpath/ledger.py` still runs separately from `HotPathEngine`.

## Optional compiled R47 control path

`config/live/hotpath.yaml` defaults to `mode: off`. `HotpathAssembly` lazily
builds the kernel after family resolution. With runtime bindings, `RiskPublisher`
mirrors risk configuration and StormGuard into control words. Shadow publication
never adopts kernel daily-loss requests or calls the engine's daily-loss halt
check; enforce adopts those transitions.

```text
StrategyRunner.process_event -> OrderedIngress -> SpscRing -> HotPathEngine
           |                                             |
           v                                             v
unchanged Python R47 ----------------------> LockstepComparator
                                                         |
                                         mismatch -> disarm()
                                                         |
                                  AutoRecoveryCoordinator.escalate
                                                         |
                                  await cancel-all / reconcile
                                                         |
                         prepare_recovery: stop producers + kernel
                                                         |
                         seed_strategy: full R47 / consumed book state
                                                         |
                       fresh publish + N agreeing events -> arm_trading
```

In enforce mode, kernel NEW commands reach the loop dispatcher, which checks the
current arm generation and `SharedAdmission` before `OrderAdapter`. Kernel cancel
commands use the Python reference's captured target order IDs, including IDs its
cancel hook has already cleared. HALT still allows cancels; unknown StormGuard
states reject NEW. Shadow keeps Python order routing and never dispatches kernel
orders.

`ExecutionRouter` publishes fill feedback only after the position store applies
a deduplicated fill; the same router path settles shared admission. Terminal
feedback waits for the broker-reported fills, and submitted order events update
tracked sides through `StrategyRunner`. `OrderedIngress` tags feedback with the
market-ring head so the kernel applies it after earlier market events. During a
reseed, Python continues consuming events while kernel feedback is suppressed;
the complete loop-owned snapshot includes those changes exactly once. Warm PE
queues/counts, MFG state, quote state and global QI counters survive recovery.
The consumed normalized tick direction is preserved at ingress.

Teardown closes ingress and publisher subscriptions, stops the command consumer
and kernel, aborts remaining commands, then closes the journal.

## Overview

```
┌─────────────────────────────────────────────────────────────────────────┐
│                        HFT Platform Runtime Chains                      │
│                                                                         │
│  Chain 1: Market Data    Exchange → Broker → Normalize → LOB →          │
│                          Feature → RingBufferBus                        │
│                                                                         │
│  Chain 2: Decision       Bus → Strategy → Risk/Gateway → OrderAdapter   │
│                          → Broker API                                   │
│                                                                         │
│  Chain 3: Execution      Broker callbacks → ExecutionRouter →           │
│                          Positions → Reconciliation → Bus               │
│                                                                         │
│  Chain 4: Recording      Events → Batcher → ClickHouse / WAL           │
│                                                                         │
│  Chain 5: Safety         StormGuard FSM ↔ all planes                    │
│                          AutonomyMonitor → PlatformDegrade              │
│                                                                         │
│  Chain 6: Operations     SessionGovernor → TrackGate → Notifications    │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Chain 1: Market Data Pipeline

**Path**: Exchange → BrokerFacade → raw_queue → Normalize → LOB → Feature → Bus

### Stage Diagram

```
Shioaji Thread              │  asyncio Event Loop Thread
                            │
[Exchange]                  │
  ↓                         │
BrokerCallback              │
  ↓                         │
_on_shioaji_event()  ───────┼──→ call_soon_threadsafe(_enqueue_raw)
  (broker thread)           │         ↓
                            │    raw_queue.put_nowait()
                            │         ↓ (async get)
                            │    MarketDataService.run()
                            │         ↓
                            │    _process_raw()
                            │      ├─ normalize_tick()  → TickEvent
                            │      └─ normalize_bidask() → BidAskEvent
                            │         ↓
                            │    LOBEngine.process_event() → LOBStatsEvent
                            │         ↓
                            │    FeatureEngine.process_lob_stats() → FeatureUpdateEvent
                            │         ↓
                            │    RingBufferBus.publish_nowait()
                            │      (lock-free, O(1))
```

### Hop-by-Hop Detail

| # | Function | File | Data In → Out | Mechanism | Latency |
|---|----------|------|---------------|-----------|---------|
| 1 | `_on_shioaji_event()` | `services/market_data.py` | Raw dict/obj → (exchange, msg) | Broker thread callback | **Blocking** (must be <1μs) |
| 2 | `call_soon_threadsafe()` (inside `_on_shioaji_event`) | `services/market_data.py` | (exchange, msg) | **Thread boundary** | Async transition |
| 3 | `_enqueue_raw()` | `services/market_data.py` | → `raw_queue` | `asyncio.Queue.put_nowait()` | Non-blocking O(1) |
| 4 | `MarketDataService.run()` main loop | `services/market_data.py` | `raw_queue.get()` | Async dequeue | Event-loop wait |
| 5a | `normalize_tick()` | `feed_adapter/normalizer.py` | Raw → `TickEvent` (price x10000) | Inline, Python | Sync <10μs |
| 5b | `normalize_bidask()` | `feed_adapter/normalizer.py` | Raw → `BidAskEvent` (np.int64) | Inline, Python | Sync <10μs |
| 6 | `LOBEngine.process_event()` | `feed_adapter/lob_engine.py` | BidAsk/Tick → `LOBStatsEvent` | In-memory book | Sync <5μs |
| 7 | `FeatureEngine.process_lob_stats()` | `feature/engine.py` | LOBStats → `FeatureUpdateEvent` (27 features) | Inline, Python | Sync <20μs |
| 8 | `RingBufferBus.publish_nowait()` | `engine/event_bus.py` | Event → ring buffer cursor | Lock-free single-writer | Sync O(1) <1μs |

NOT VERIFIED: the Latency column and the "10-100μs" total below were not re-checked against the Python-only path after the Rust removal (2026-11-23).

### Thread Boundaries

- **Only one crossing**: Broker thread → asyncio event loop via `call_soon_threadsafe()`
- Stages 4-8 all execute on **single asyncio event loop thread** — no locks needed
- Total pipeline latency (queue dequeue → bus publish): typically **10-100μs**

### Backpressure

- `raw_queue` full → **drop** message, increment `_raw_dropped_count`
- Never blocks broker thread (would stall all market data)

### Key Env Vars

| Variable | Default | Controls |
|----------|---------|---------|
| `HFT_FEATURE_ENGINE_ENABLED` | `1` | Skip stage 7 if `0` |
| `HFT_EVENT_MODE` | `event` | `tuple` mode skips dataclass allocation |
| `HFT_MD_WORKERS` | `0` | N symbol-sharded MD worker threads (0 = single-loop path) |
| `HFT_MD_COMMIT_BUDGET` | `256` | Max results committed per loop turn with workers on |

### Sharded Workers (`HFT_MD_WORKERS`, default 0 = off)

With `HFT_MD_WORKERS=0` the chain above is unchanged. With N >= 1
(`services/_md_sharded.py`):

```
broker thread: _on_shioaji_event --offer()--> ShardedMDPipeline
  crc32(symbol) % N (shard cache capped at 4096) -> worker inbox
     | (bounded deque, raw_queue_size // N); overflow: drop + per-worker
     | counter; loop polls each drain and every 10 ms -> _escalate_raw_drop(n)
     v   (same metric / StormGuard ladder, consecutive = max over shards)
worker thread k: normalize -> LOBEngine.process_event -> features
                 -> (symbol, event, stats, feature_update, l1, features)
     | SPSC outbox deque, one call_soon_threadsafe per batch
     v
event loop: ShardedMDPipeline.drain()  <= HFT_MD_COMMIT_BUDGET (256)/turn,
  then loop.call_soon(drain) so fills / CANCEL / HALT callbacks run between
  -> drop stale-epoch results -> CommittedMDView.publish -> feed-gap stamp
  -> first-event log / feed counters -> recorder -> bus -> redis
```

- Per-symbol order is kept (one worker per symbol, FIFO outbox); cross-symbol
  order is not.
- Hot-path tap: `offer(raw, tap_seq)` queues a tapped quote with its tap
  sequence; the worker sets it pending for its normalizer around that compute,
  so committed events and the R47 `LOBStatsEvent` carry it as at N=0. The
  lockstep keys by (tap sequence, symbol), so cross-symbol reordering only
  delays pairing; a pair still has to complete within the comparator's 1 s
  window, as at N=0.
- Only the loop publishes to the bus, so `HFT_BUS_SINGLE_WRITER=1` stays valid.
- Loop readers use `CommittedMDView`, never worker-mutated state: strategy
  sources (`StrategyRunner.bind_committed_md_view`: L1, book snapshot,
  feature tuple/value/view, staleness), the TCA mid in `bootstrap.py`, and
  `PriceBandValidator` when given the view (freshness from committed L1 ts).
- Worker StormGuard calls go through a loop-forwarding proxy held by the
  workers only; `svc._storm_guard` stays the real guard. Norm/feature
  failure counters are per worker. Feature shadow parity is skipped.
- LOB/feature resets (`_trigger_reconnect`, `_apply_post_reconnect_resets`,
  `QuoteConnectionPool._notify_warmup_reset` via `set_reset_router`) are
  queued as commands on each owning worker, ordered with its events, and
  touch only the named symbols; the loop never blocks. Events before the
  command are computed and committed (recorded, published) as the single-loop
  path handles events processed before its reset; the reset marker then
  clears the committed view for those symbols. After a successful reconnect
  the queued inputs are drained (`stale_drained`, logged), matching the
  DATA-010 raw_queue drain. If the reset cannot be queued
  (pipeline down), `_trigger_reconnect` reports DISCONNECTED, not CONNECTED.
- Worker crash: admission stops, `trigger_halt("md_worker_crash: ...")`,
  `run()` raises `MDWorkerCrashedError` so the supervisor sees the task fail.
- Bench: `scripts/latency/md_sharded_bench.py`.

---

## Chain 2: Decision Pipeline

**Path**: Bus → Strategy → Risk → Order → Broker API

### Stage Diagram

```
RingBufferBus
  ↓ (async consume)
StrategyRunner.process_event()
  ↓
strategy.handle_event() → List[OrderIntent]
  ↓ (populate decision_price, filter by TrackGate)
  ↓
  ├─── [Without Gateway] ──────────────────────────┐
  │  risk_queue.put_nowait(intent)                  │
  │    ↓                                            │
  │  RiskEngine.run() → evaluate() → OrderCommand   │
  │    ↓  SharedAdmission.admit(cmd) [enforce only] │
  │  order_queue.put_nowait(cmd)                    │
  │                                                 │
  ├─── [With Gateway] ─────────────────────────────┐│
  │  LocalIntentChannel.submit_nowait(intent)      ││
  │    ↓                                           ││
  │  GatewayService._process_envelope()            ││
  │    1. Dedup → 2. Policy → 3. Exposure          ││
  │    4. Risk → 5. Command → 5b. Admission        ││
  │    6. Dispatch                                 ││
  │    7. Commit                                   ││
  │    ↓                                           ││
  │  await OrderAdapter.execute_with_outcome(cmd) ││
  └────────────────────────────────────────────┼───┘│
                                               │    │
  OrderAdapter.run() → execute(cmd) ←──────────┴────┘
    ↓ the single order gate (B2): order mode, HALT, dedup,
    │   rate limits, CBs, platform reduce-only, shadow,
    │   client validate; execute() returns False on refusal
    ↓
  _api_queue → _api_worker
    ↓ re-checks HALT, then broker back-pressure (NEW/AMEND
    │   refused while the broker has not answered for >= 1 s)
    ↓
  _dispatch_to_api() → broker.place_order()
    (re-checks HFT_ORDER_MODE: the HALT drain calls it directly)
```

### Hop-by-Hop Detail

| # | Function | File | Data In → Out | Mechanism |
|---|----------|------|---------------|-----------|
| 1 | `StrategyRunner.run()` | `strategy/runner.py` | Bus consume → events | `async for event in bus.consume()` |
| 2 | `process_event()` | `strategy/runner.py` | Event → `List[OrderIntent]` | Inline dispatch to strategies |
| 3a | `risk_queue.put_nowait()` | `strategy/runner.py` | OrderIntent | `asyncio.Queue` (no gateway) |
| 3b | `channel.submit_nowait()` | `gateway/channel.py` | OrderIntent → IntentEnvelope | `LocalIntentChannel` (with gateway) |
| 4a | `RiskEngine.evaluate()` | `risk/engine.py` | OrderIntent → `RiskDecision` | Sync validator chain |
| 4b | `GatewayService._process_envelope()` | `gateway/service.py` | Envelope → 7-step pipeline | Dedup→Policy→Exposure→Risk→Cmd→Dispatch→Commit |
| 4c | `OrderAdapter.execute_with_outcome()` | `order/adapter.py` | OrderCommand → dispatch outcome | Proven local refusals release gateway exposure; unknown outcomes retain it |
| 5 | `RiskEngine.create_command()` | `risk/engine.py` | OrderIntent → `OrderCommand` | Attach deadline_ns, storm_guard_state |
| 5b | `SharedAdmission.admit()` | `risk/admission.py` | OrderCommand → reserve or refuse | `HFT_PENDING_LEDGER=enforce` only; one object for both paths (gateway gets `risk_engine.admission`); DLQ replay calls `revalidate()` excluding the own reservation; a dropped DLQ entry or a `NOT_SENT` outcome calls `release()` |
| 6 | `order_queue.put_nowait()` | — | OrderCommand | `asyncio.Queue` (no gateway; the gateway awaits `execute_with_outcome()` directly) |
| 7 | `OrderAdapter.execute()` | `order/adapter.py` | OrderCommand → `_api_queue`, or False | The single order gate on both paths |
| 7b | `SharedAdmission.authorize_send()` | `risk/admission.py` | Reserved NEW → single attempt | After API capacity becomes available, await durable `mark_sent` and recheck command identity, account, limits, position, HALT, deadline and order mode. Cancellation during confirmation releases the uncalled order. |
| 8 | `_dispatch_to_api()` | `order/adapter.py` | → `broker.place_order()` | Thread pool via `asyncio.to_thread()` |

### Strategy Dispatch Details

- **Staleness guard**: Skip events older than `HFT_STALE_EVENT_THRESHOLD_MS` (500ms)
- **Circuit breaker**: 3-state FSM (Normal→Degraded→Halted) per strategy
- **Timeout**: Max `HFT_STRATEGY_TIMEOUT_MS` (50ms) per handler
- **Intent flood cap**: Max `HFT_MAX_INTENTS_PER_EVENT` (20) intents per event
- **Decision price**: Auto-populated from `LOBEngine.get_l1_scaled(symbol)`
- **Session filter**: TrackGate blocks NEW during CLOSE_ONLY/FORCE_FLAT phases

### OrderAdapter 10-Step Pipeline

```
1. HALT state check         → pass CANCEL, FORCE_FLAT and a NEW that only closes; refuse the rest
2. Idempotency dedup        → skip CANCEL/FORCE_FLAT
3. Per-symbol rate limit    → HARD → DLQ
4. Per-strategy circuit CB  → block if open
5. Global circuit breaker   → block if open
6. Global rate limit        → 180 soft / 250 hard per 10s
7. Platform degrade check   → reduce-only enforcement
8. Shadow mode intercept    → log, skip broker
9. Client validation        → hasattr checks
10. Dispatch or queue       → coalescing in _api_worker (5ms window)
```

### Backpressure

| Queue | On Full | Effect |
|-------|---------|--------|
| `risk_queue` | `QueueFull` → drop intent | `RiskFeedback` sent to strategy |
| `LocalIntentChannel` | `QueueFull` → reject | Envelope routed to DLQ |
| `order_queue` | `QueueFull` → DLQ entry | OrderCommand saved to dead letter |

### Key Env Vars

| Variable | Default | Controls |
|----------|---------|---------|
| `HFT_GATEWAY_ENABLED` | `0` | Route through 7-step gateway |
| `HFT_PENDING_LEDGER` | `enforce` | Boot-only; `enforce` binds `SharedAdmission` (pending-exposure reservation before queueing, gateway `ExposureStore` age release disabled, startup refused with more than one configured trading account) |
| `HFT_STRATEGY_TIMEOUT_MS` | `50` | Max handler execution time |
| `HFT_MAX_INTENTS_PER_EVENT` | `20` | Intent flood cap |
| `HFT_STALE_EVENT_THRESHOLD_MS` | `500` | Skip stale events |
| `HFT_ORDER_SHADOW_MODE` | `0` | Log orders without broker submission |
| `HFT_API_COALESCE_WINDOW_S` | `0.005` | 5ms order coalescing |
| `HFT_STRICT_PRICE_MODE` | `1` | Reject float prices |

---

## Chain 3: Execution Pipeline

**Path**: Broker callbacks → ExecutionRouter → Positions → Reconciliation

### Stage Diagram

```
Broker Thread                │  asyncio Event Loop Thread
                             │
[Broker order/deal callback] │
  ↓                          │
call_soon_threadsafe() ──────┼──→ raw_exec_queue.put_nowait()
                             │         ↓ (async get)
                             │    ExecutionRouter.run()
                             │         ↓
                             │    ExecutionNormalizer
                             │      ├─ .normalize_fill() → FillEvent
                             │      └─ .normalize_order() → OrderEvent
                             │         ↓
                             │    [FillEvent path]
                             │      ├─ Dedup check (OrderedDict, 10K bound)
                             │      ├─ PositionStore.on_fill() → PositionDelta
                             │      ├─ RiskEngine.notify_fill_pnl()
                             │      ├─ Bus.publish_nowait(PositionDelta)
                             │      ├─ Bus.publish_nowait(FillEvent)
                             │      └─ recorder_queue (direct + WAL fallback)
                             │
                             │    [OrderEvent path]
                             │      ├─ Bus.publish_nowait(OrderEvent)
                             │      └─ Terminal state → cleanup live_orders
```

### Thread Boundary Entry (`services/system.py:963-976`)

```python
def _on_exec(self, topic, data):
    # Runs in Shioaji broker thread
    event = RawExecEvent(topic, data, timebase.now_ns())
    self.loop.call_soon_threadsafe(self._safe_enqueue_exec, event)
```

- `_safe_enqueue_exec()` → `raw_exec_queue.put_nowait()`
- Queue full → overflow buffer (4K max) + metric
- 3+ consecutive overflows → `storm_guard.trigger_halt("exec_queue_overflow_repeated")`

### Key Mechanisms

- **Fill deduplication**: Bounded `OrderedDict` (10K entries), synthetic dedup key: `"{symbol}|{order_id}|{side}|{price}|{qty}|{match_ts_ns}"`. A key is registered only after `PositionStore.on_fill` has applied the fill, so an orphan routed to the DLQ, or a fill whose apply raised, can still be applied by the DLQ retry or a broker replay
- **Daily-loss feed**: `RiskEngine.notify_fill_pnl` receives the realized-PnL change net of `fill.fee` (the all-in charge, tax included); an opening fill sends its fee as a loss
- **Recovered lots**: a fill takes a parked recovery lot only for a key with no live position, and never one recorded under another strategy. Risk, MtM, loss exit, reconciliation, the flattener, the PnL snapshot exporter and the daily report read positions plus recovery (`snapshot_open_positions` / `snapshot_positions_with_recovery`)
- **Orphaned fills**: strategy_id="UNKNOWN" → `OrphanedFillDLQ`, retry every 100 events
- **Position update**: Atomic under `_fill_lock` (threading.Lock) for position and recovery state
- **TCA enrichment**: `cmd_tca_map[order_id]` → `decision_price` + `arrival_price` stamped on FillEvent
- **Recording safety**: Direct `recorder_queue` write (bypasses Bus to prevent tick flood overwriting fills)
- **WAL fallback**: When `recorder_queue` full → WALWriter for fill durability

### Reconciliation Paths

| Type | Trigger | Action on Mismatch |
|------|---------|-------------------|
| **Periodic** | `ReconciliationService.sync_portfolio()` | Critical → HALT; non-critical → reduce-only after 2 observations |
| **Startup** | `StartupPositionVerifier.recover()` | Dual-source merge (checkpoint + broker); critical → HALT |
| **Checkpoint** | `PositionCheckpointWriter` every N seconds | Atomic JSON + SHA-256 integrity |

### Position PnL (Scaled Integer)

```
LONG close:  PnL = (fill_price - avg_price) × close_qty × multiplier
SHORT close: PnL = (avg_price - fill_price) × close_qty × multiplier
Avg price:   new_avg = (2×total_val + net_qty) // (2×net_qty)  [rounding correction]
```

---

## Chain 4: Recording Pipeline

**Path**: Events → Batcher → ClickHouse / WAL

### Two Recording Modes

```
Mode A: Direct (HFT_RECORDER_MODE=direct)
─────────────────────────────────────────
  recorder_queue.put_nowait()  ← MarketDataService, ExecutionRouter
       ↓ (async get)
  RecorderService.run()
       ↓
  Schema extractor (fast-path, avoids serialize())
       ↓
  Batcher.add() → ColumnarBuffer (double-buffer)
       ↓ (flush on count OR time threshold)
  Batcher.flush() → swap buffers (zero-copy)
       ↓
  DataWriter.write_columnar() → ClickHouse INSERT
       ↓ (on failure)
  WALWriter fallback → .wal/ directory


Mode B: WAL-First (HFT_RECORDER_MODE=wal_first)
────────────────────────────────────────────────
  recorder_queue.put_nowait()
       ↓
  RecorderService.run()
       ↓
  WALFirstWriter.write() → DiskPressureMonitor.get_level()
       ↓ (if OK/WARN)
  WALBatchWriter → .wal/ files (batch interval + max rows)
       ↓ (separate process)
  WALLoaderService.run() → poll .wal/ → parse JSONL
       ↓
  Shard claim (fcntl LOCK_EX) → ClickHouse INSERT
       ↓ (on failure)
  original WAL retained for retry (no additional DLQ copy)
```

### Backpressure Cascade

```
recorder_queue full → DROP event (never block hot path)
  ↓
GlobalMemoryGuard budget exceeded → evict low-priority batchers
  ↓
DiskPressureMonitor levels:
  OK       → write normally
  WARN     → write, log warning
  CRITICAL → per-topic policy (write/drop/halt)
  HALT     → reject all writes
```

### GlobalMemoryGuard Priority

| Table | Priority | Evicted First? |
|-------|----------|---------------|
| `hft.fills` | 110 | Last |
| `hft.orders` | 105 | — |
| `hft.market_data` | 100 | — |
| `hft.risk_log` | 50 | — |
| `hft.latency_spans` | 10 | First |

### Key Env Vars

| Variable | Default | Controls |
|----------|---------|---------|
| `HFT_RECORDER_MODE` | `direct` | `direct` or `wal_first` |
| `HFT_RECORDER_DROP_ON_FULL` | `1` | Drop on queue full |
| `HFT_GLOBAL_BUFFER_MAX_ROWS` | `50000` | Cross-table memory budget |
| `HFT_WAL_BATCH_INTERVAL_MS` | `1000` | WAL batch flush interval |
| `HFT_WAL_BATCH_MAX_ROWS` | `5000` | WAL batch max rows |
| `HFT_WAL_HALT_MB` | `500` | WAL dir size → HALT |

---

## Chain 5: Safety Pipeline

**Path**: StormGuard FSM ← signals → HALT cascade → Autonomy degradation

### StormGuard FSM

```
                    ┌─────────────────────────────────────────┐
                    │            StormGuard FSM                │
                    │                                         │
  feed_gap ────────→│  NORMAL ──→ WARM ──→ STORM ──→ HALT    │
  order_rtt_us ───→│    ↑                              │     │
  latency_us ─────→│    └──── manual rearm ←───────────┘     │
  component fail ─→│         (cooldown + N consecutive clears)│
  bus overflow ───→│                                         │
  DriftBurst ─────→│  Escalation: instant (WARM at most)     │
                    │  De-escalation: cooldown + hysteresis   │
                    └─────────────────────────────────────────┘
```

### Threshold Evaluation (Priority Order)

```python
# HALT: never from update(). Only trigger_halt() -- daily-loss hard limit,
# kill switch, manual latches, reconciliation, bus overflow, lease loss.
# StormGuard reads no PnL (B4a, 2026-10-23); DailyLossLimitValidator is the
# one loss definition (the trading day's net change).

# STORM triggers
latency_us >= 20_000 (20ms)                           → STORM
broker order path silent >= 10_000_000 (10s)          → STORM (broker_stall_storm_us)
3 orders with rtt >= order_rtt_storm_us within 60s    → STORM, until 300s with none
                                                        (order_rtt_storm_us = 0: off
                                                         by default since 2026-11-02)
feed_gap_s >= 1.0 (when session_active)               → STORM
feature_failure_active OR norm_failure_active          → STORM

# WARM triggers
latency_us >= 5_000 (5ms)                             → WARM
order_rtt_us >= 1_500_000 (1.5s)                      → WARM
DriftBurst toxicity > 0.5 (update_with_lob)           → WARM (never higher)
```

### Broker back-pressure (not a state)

`OrderAdapter._run_blocking_call` registers every place/cancel/update broker
call with `BrokerStallTracker` (`order/broker_stall.py`) until it ends, past
the `HFT_API_TIMEOUT_S` wrapper timeout included, or for at most 300 s.
*Silence* covers the oldest still-waiting call sent after the newest call the
broker has answered, measured from the later of its send time and the last
answer's arrival (a call queued behind a stuck one starts counting when that
one comes back). A waiting call sent before an answered one is a lost reply,
not silence. While
silence >= `broker_backpressure_silence_us` (1 s), a NEW/AMEND that does not
reduce a position is refused with
`BROKER_BACKPRESSURE`:

```
  RiskEngine.evaluate()
    storm_guard.validate(intent)
      _validate_locked()        HALT / STORM policy (state)
      backpressure_blocks()     silence >= 1 s ? -> (False, "BROKER_BACKPRESSURE")
  ...
  OrderAdapter._api_worker()
    HALT re-check (same rule; a kernel NEW is refused too)
    _backpressure_blocks()      same predicate, for commands queued
                                before the stall began
      -> _reject_before_dispatch(BROKER_BACKPRESSURE)   refusal, not DLQ
         order_local_reject_total{reason="broker_backpressure"}
```

No transition, no cooldown: the broker's answer to the waiting call releases it. Silence
>= `broker_stall_storm_us` (10 s) is fed to `update()` and enters STORM
through the normal state machine. Both thresholds come from
`HFT_STORMGUARD_BROKER_BACKPRESSURE_SILENCE_US` /
`HFT_STORMGUARD_BROKER_STALL_STORM_US` or the risk config's
`global_defaults`, which `RiskEngine` now applies at boot as well as on
SIGHUP (env wins). Metrics: `order_broker_silence_seconds`,
`order_broker_inflight`, `order_broker_silence_episode_seconds`.

### De-escalation Rules

- HALT → lower: requires `HFT_STORMGUARD_HALT_COOLDOWN_S` (60s) + 5 consecutive clears
- STORM → lower: requires `HFT_STORMGUARD_STORM_COOLDOWN_S` (30s) + 5 consecutive clears
- Component failures hold STORM with anti-flap hold (`_FEATURE_RECOVERY_HOLD_S` = 5s)
- Boot-recovery hold: every boot with orders enabled enters HALT through
  `engage_boot_recovery_halt` and cannot de-escalate until
  `AutoRecoveryCoordinator` (`execution/auto_recovery.py`) calls
  `release_boot_recovery_hold` after cancelling working orders, seeing two
  identical quiet broker snapshots, and seeding `PositionStore` from the broker.
  Runbook: `docs/runbooks/halt-recovery.md` ("Restart: automatic recovery")

### Who Calls StormGuard?

| Caller | File | Method | Trigger |
|--------|-----------|--------|---------|
| `HFTSystem._supervise()` | `services/system.py` | `update(latency_us=, feed_gap_s=)` (order RTT drained from `observe_order_rtt_us`) | Supervision loop, 1 s tick; MtM goes to `RiskEngine.update_unrealized_pnl`, not StormGuard |
| `HFTSystem._supervise()` | `services/system.py` | `update_with_lob(mid, spread, imbalance, ts)` | DriftBurstDetector toxicity |
| `MarketDataService` | `services/market_data.py` | `report_feature_failure()` / `report_norm_failure()` | FeatureEngine or Normalizer errors |
| `RingBufferBus` | `engine/event_bus.py` | `trigger_halt("bus_overflow_cascade")` | Sustained bus overflow |
| `ReconciliationService` | `execution/reconciliation.py` | `trigger_halt("reconciliation_critical")` | Critical position mismatch |
| `DailyLossLimitValidator` | `risk/validators.py` | `trigger_halt("daily_loss_hard")` | Hard loss limit breached |
| `HFTSystem._safe_enqueue_exec()` | `services/system.py` | `trigger_halt("exec_queue_overflow_repeated")` | 3+ consecutive exec queue overflows |
| `AutoRecoveryCoordinator` | `execution/auto_recovery.py` | `engage_boot_recovery_halt` / `release_boot_recovery_hold` | Every boot with orders enabled; released once the broker book is quiet and the store matches it |

### HALT Effects

| Component | Check | Behavior |
|-----------|-------|----------|
| `RiskEngine.evaluate()` | `storm_guard.validate(intent)` | Block NEW; allow CANCEL/FORCE_FLAT |
| `GatewayPolicy.gate()` | `storm_guard.state >= HALT` | Block NEW/AMEND; allow CANCEL and reducing orders |
| `OrderAdapter.execute()` | `cmd.storm_guard_state == HALT` | Block unless safety-exempt |
| `cancel_all_live_orders()` | Not called anywhere in `src/` (`order/halt_canceller.py`) | None (when invoked: cancels all live orders in batches of 20, 5ms delay) |
| `HaltFlattener` | Not constructed anywhere (`risk/halt_flattener.py`) | None |
| `LossExitController` | `HFTSystem._run_loss_exit()`, supervisor tick (1 Hz) | FORCE_FLAT (IOC, marketable limit) into `risk_queue` while the daily-loss stop is latched with a position open, a position's since-entry loss reaches `intraday_pnl.position_loss_limit_ntd`, or the contract is past `expiry_guard.cutoff` on its delivery date |

The daily-loss total is realized today plus unrealized measured from the day's
opening mark (`DailyLossLimitValidator.daily_unrealized()`), so a lot carried
overnight does not bring earlier days' losses into the new day; the
per-position limit above bounds those. `ExpiringContractValidator` refuses
openers on a monthly future from `expiry_guard.cutoff` on its delivery date.

### Autonomy Degradation Cascade

```
AutonomyMonitor._evaluate()
  ├─ Broker disconnect > 300s    → enter_reduce_only("broker_unavailable")
  ├─ Feed gap > 120s             → enter_reduce_only("feed_gap_majority")
  ├─ Reconnect flapping > 5      → enter_reduce_only("feed_reconnect_flapping")
  ├─ Queue depth > 5000          → enter_reduce_only("queue_depth_exceeded")
  ├─ RSS memory > 2048 MB        → enter_reduce_only("rss_unhealthy")
  ├─ WAL backlog > 200 files     → enter_reduce_only("wal_backlog_unhealthy")
  └─ Reconciliation drift 2+     → enter_reduce_only("reconciliation_drift")

PlatformDegradeController
  ├─ reduce_only_active = True
  ├─ allow_intent(NEW, opens_risk=True) → False
  ├─ allow_intent(CANCEL) → True
  └─ Auto-recovery: feed_reconnect/feed_gap reasons recover after 60s cooldown
     Non-recoverable reasons require manual rearm

ManualRearmGate
  └─ File-based: outputs/production_rollout/autonomy/runtime_state.json
```

### Evidence Trail

All transitions logged to:
- `{base_dir}/{YYYYMMDD}/state_timeline.jsonl` — machine-readable
- `{base_dir}/{YYYYMMDD}/alert_digest.md` — human-readable
- `{base_dir}/runtime_state.json` — current state

---

## Chain 6: Operations Pipeline

**Path**: Session lifecycle → Phase filtering → Notifications

### Session Phase State Machine

```
INIT → PRE_OPEN → OPEN → CLOSE_ONLY → FORCE_FLAT → CLOSED
                                                       ↓
                                                 DailyReportService
                                                       ↓
                                                 NotificationDispatcher
```

### Multi-Track Schedules

| Track | Product | Day Session | Night Session |
|-------|---------|-------------|---------------|
| `stock` | TWSE equities | 09:00-13:30 | — |
| `futures_day` | TAIFEX futures | 08:45-13:45 | — |
| `futures_night` | TAIFEX futures | — | 15:00-05:00 (next day) |

### TrackGate Intent Filtering

```python
# In StrategyRunner.process_event():
phase = track_gate.get_phase(intent.symbol)

OPEN:       all intents allowed
CLOSE_ONLY: only CANCEL, FORCE_FLAT, IOC
FORCE_FLAT: only CANCEL, FORCE_FLAT
CLOSED:     all intents blocked
```

### Phase Callbacks

| Phase Transition | Action |
|-----------------|--------|
| → PRE_OPEN | Health preflight checks |
| → OPEN | Enable trading, start strategies |
| → CLOSE_ONLY | Block new positions, allow closing |
| → FORCE_FLAT | `PositionFlattener.flatten_all()` |
| → CLOSED | `DailyReportService.on_session_closed()` → Telegram report |

### Notification Delivery

| Type | Channel | Retry | Rate Limit |
|------|---------|-------|------------|
| **Critical** (HALT, daily loss, margin) | Telegram + Webhook | 3x exponential backoff | No |
| **Non-critical** (reconnect, heartbeat) | Telegram only | None | 1/second |
| **AlertManager** | HTTP webhook → Telegram bridge | N/A | N/A |

### Boot Sequence (SystemBootstrapper)

```
1.  Config loading (5-layer merge)
2.  Secret validation (validate_secrets)
3.  Broker client initialization
4.  Bounded queue creation (5 queues)
5.  Schema migration (auto-apply ClickHouse DDL)
6.  SessionGovernor + AutonomyMonitor
7.  RecorderService (MUST be first — fill durability)
8.  MarketDataService
9.  ExecutionRouter + ExecutionGateway
10. RiskEngine or GatewayService
11. OrderAdapter
12. Position recovery (StartupPositionVerifier); with auto recovery on, the
    boot HALT is engaged before the order login and a quantity mismatch
    takes the broker quantity
13. CheckpointWriter (deferred until auto recovery arms)
14. ReconciliationService
15. StrategyRunner
15a. AutoRecoveryCoordinator (after exec_router): cancel working orders,
     wait for quiescence, seed positions from the broker, release the hold
16. HealthServer (/healthz, /readyz, /status)
```

---

## Cross-Chain Interactions

### Queue Topology

```
                    ┌──────────────┐
                    │  raw_queue   │ ← Broker MD callbacks
                    │  (bounded)   │
                    └──────┬───────┘
                           ↓
                  MarketDataService
                           ↓
              ┌────────────────────────┐
              │    RingBufferBus       │ ← publish_nowait()
              │    (65536 ring)        │
              └───┬──────────┬─────┬──┘
                  ↓          ↓     ↓
          StrategyRunner  Recorder  (other consumers)
                  ↓
         ┌────────────────┐     ┌──────────────────┐
         │  risk_queue    │ OR  │ LocalIntentChannel│
         │  (bounded)     │     │ (TTL + DLQ)       │
         └───────┬────────┘     └────────┬──────────┘
                 ↓                       ↓
           RiskEngine            GatewayService
                 ↓                       ↓
         ┌───────────────┐
         │  order_queue  │
         │  (bounded)    │
         └───────┬───────┘
                 ↓
           OrderAdapter → Broker API

                    ┌──────────────────┐
                    │  raw_exec_queue  │ ← Broker exec callbacks
                    │  (bounded)       │
                    └──────┬───────────┘
                           ↓
                    ExecutionRouter
                     ├─→ PositionStore
                     ├─→ RingBufferBus (republish)
                     └─→ recorder_queue

         ┌──────────────────┐
         │  recorder_queue  │ ← MD events + fills
         │  (bounded, drop) │
         └──────┬───────────┘
                ↓
          RecorderService → ClickHouse / WAL
```

### Invariants

1. **Recording NEVER blocks hot path** — `put_nowait()` with drop policy
2. **Normalizer output always scaled integers** (x10000) — never raw floats downstream
3. **Event timestamps use `timebase.now_ns()`** (monotonic-aligned) — never `datetime.now()`
4. **Broker callbacks run in separate thread** — must use `call_soon_threadsafe()` to cross into event loop
5. **HALT blocks new orders** — CANCEL and FORCE_FLAT always allowed
6. **Fill recording uses direct queue** (not Bus) — prevents tick flood from overwriting fills

<!-- AUTO-GENERATED from source code trace 2026-04-06 -->


## Compiled shadow quote ingress (P2)

The `hotpath.mode` / `hotpath.drive` switch is owned by
`src/hft_platform/hotpath/assembly.py` and configured in `config/live/hotpath.yaml`.

```
Shioaji SDK thread -> TickDispatcher.enqueue_tick -> T_CB = read_tsc()
  -> HotpathAssembly.ingest_callback -> QuotePacker -> event ring COMMIT
  -> inline: HotPathEngine.drain(256, 256), nogil
  -> legacy queue -> worker -> MarketDataService._on_shioaji_event
Fubon SDK thread -> _on_ws_message: T_CB -> parse -> canonical quote
  -> same ingress (one event per fill/book) -> legacy service callback
hotpath-assembly: wait(1 ms) -> try ingress lock -> drain(256, 256)
```

Bootstrap installs one tap before subscription: Shioaji dispatcher clients keep
it through `QuoteConnectionPool` facade recreation, direct clients use the service
callback before `call_soon_threadsafe`, and Fubon delegates to its quote runtime.
Fubon stamps before JSON parsing; every fill in a sweep shares that frame's stamp.
The off path installs no tap and loads no compiled module or TSC clock; cached
`None` checks remain. It calls no Fubon stamp/packing helper.

Inline drive starts no kernel thread. The SDK callback drives the compiled kernel;
the existing sleeping assembly thread provides a bounded idle fallback, including
when the final quote waits behind feedback. Each drain applies at most 256 quotes
and 256 feedback records; quotes wait until earlier feedback has been applied.
The consumer polls without spinning. Thread drive keeps the pinned kernel thread.
Producer, idle drain, reanchor and stack detach share `_ingress_lock`; a captured
retired stack cannot accept a quote. Reanchor stays on a 10 ms cadence. No kernel
compute is scheduled on the event loop.

Overflow, malformed known quotes and stamp/ingress exceptions latch producer-owned
`K_INGRESS_FAULT`. It rejects subsequent NEW even after fault acknowledgement;
cancels retain their route. Fubon enforce refuses before SDK construction and at
the direct assembly builder because compiled order dispatch is not ported. Shadow
receives Fubon ticks and variable-depth books. This packet does not arm trading,
publish risk state or enable SDK order dispatch.

Detailed lifecycle, engine-owned journal cleanup and local latency evidence:
`docs/roadmap/p0/hotpath-wiring.md`.

## P6 compiled command dispatch seam (not enabled for enforce)

The shadow assembly uses `order/kernel_dispatch.py::ShadowStampDispatcher`
through its lazy `ShadowDispatcher` wrapper. It stamps `CMD_SDK_TSC`, raises
`DispatchNotSent`, and `CommandConsumer` records the row and emits
`FBK_RISK_FEEDBACK`, releasing R47 pending without a broker reference.

The optional prepared-send seam enters after `take_checked`. Loop-owned
`OrderAdapter.prepare_kernel_send` shares the normal gate implementation and
pre-registers early fill correlation. `DirectDispatcher` requires an explicit
fresh gate owner, the explicit seqlocked gate-word mirror and confirmed pending
mark before direct `place_order` or `cancel_order` on the consumer thread.
`register_kernel_send` confirms early ack/fill or cancel-inflight correlation on
the loop before SDK entry; `complete_kernel_send` posts result and terminal
bookkeeping back to the loop. Mirror and owner checks repeat after registration;
NEW also rechecks after mark-sent. All gate words default to refusal.
`LoopCancelSide` expands live IDs on that loop. Production enforce remains
`RefusingDispatcher`: the runtime does not yet own a compiled admission ledger
or confirmed mark-sent feedback. P4 must own
`ratelimit -> ledger_admit -> journal ADMIT`, the kernel-ledger bridge and live
gate publication/invalidation before enforce can send. See `docs/roadmap/p0/hotpath-wiring.md` for the
precise missing prerequisites and measurement exclusions.
