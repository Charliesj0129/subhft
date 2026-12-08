# order — Order Adapter & Lifecycle

> **Package**: `src/hft_platform/order/`
> **Runtime Plane**: Execution
> **Hot-Path**: `OrderAdapter._api_queue` (asyncio.Queue, bounded by `HFT_API_QUEUE_MAX`, default 1024; adapter.py:433-435)

## Overview

Order dispatch and lifecycle: global rate limiting, API-call coalescing, global and per-strategy circuit breakers, shadow mode, phantom-order tracking, the dead-letter queue (DLQ), and a HALT cancel helper.

## Files

12 Python files, no `__init__.py` (`ls src/hft_platform/order`); `dispatch_outcome.py` is not described here.

| File | Key Exports | Purpose |
|------|-------------|---------|
| `adapter.py` | `OrderAdapter` | Core dispatch; `_api_queue`; global `RateLimiter` (180 soft / 250 hard per 10 s, adapter.py:418) |
| `circuit_breaker.py` | `CircuitBreaker` (line 14), `StrategyCircuitBreakerManager` (line 66) | Global breaker and per-strategy breakers |
| `deadletter.py` | `DeadLetterQueue` (line 94), `BROKER_BACKPRESSURE` reason (line 60) | Failed-order DLQ; directory from `HFT_DLQ_DIR` |
| `shadow.py` | `ShadowOrderSink` (line 27) | Shadow-mode sink; reads `HFT_ORDER_SHADOW_MODE` (line 36) |
| `shadow_writer.py` | `ShadowOrderWriter` (line 31) | Writer used by the shadow sink |
| `explanation.py` | `OrderExplanation` (line 47), `OrderExplanationAssembler` (line 97) | Per-order explanation records |
| `order_token.py` | `OrderTokenAllocator`, `persist_next_boot`, `epoch_path_for` | Broker `custom_field` tokens built on a persisted boot epoch (see Broker order tokens) |
| `broker_stall.py` | `BrokerStallTracker` (line 47) | Tracks sent, answered and abandoned broker calls, and silence time |
| `broker_worker.py` | `BrokerCallPool`, `BrokerPoolRefused` and its subclasses `BrokerPoolSaturated`, `BrokerPoolClosed`, `BrokerPoolUnavailable` | Persistent bounded worker threads for blocking broker SDK calls; replaces the thread started per call |
| `halt_canceller.py` | `cancel_all_live_orders(order_adapter, storm_guard) -> int` (line 31) | Enqueues CANCEL for live orders when StormGuard state is HALT (line 44) |
| `dispatch_outcome.py` | `DispatchOutcome.NOT_SENT` | Explicit evidence that a command was refused before any broker dispatch |
| `command_consumer.py` | `CommandConsumer`, `take_checked`, `AdapterOrderBuilder`, `LoopDispatcher`, `LoopAbortRelay`, `AbortRecord`, `DispatchNotSent` | Dedicated thread that takes compiled-kernel commands, re-checks HALT and the deadline, then builds and dispatches the order (not wired) |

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

## Command consumer (`command_consumer.py`)

Not wired: only `scripts/roadmap/orderpath_latency.py` and the tests import it. It is the only consumer of the
compiled kernel's command ring (do not also call `HotPathEngine.take_commands`). It runs on its own thread
(`order-command-consumer`), so it never blocks the event loop.

```text
 kernel emit_intents --write_cmd--> cmd ring (SpscRing, CMD_WIDTH 32)
                                        |  load_acquire(HEAD)
 thread "order-command-consumer"        v
  take_checked (numba nogil, no Python object is built before it returns)
    take_cmd: copy row, stamp CMD_TAKE_TSC in the copy, release the slot
    OP_NEW and HALT word / unknown word / row HALT  -> V_ABORT_HALT
    OP_NEW and deadline != 0 and now_mono > deadline -> V_ABORT_DEADLINE
    otherwise                                        -> V_GO
  V_GO : builder(ints) -> OrderCommand -> LoopDispatcher
         -> run_coroutine_threadsafe -> OrderAdapter.execute_with_outcome
  abort: on_abort(AbortRecord) -> ledger owner: abort_uncalled(key)
         push_feedback(FBK_RISK_FEEDBACK) -> kernel: R47 pending -1
```

- The idle loop spins with `cpu_relax` for 50 us after the last activity, then polls once per 100 us
  `time.sleep`. A command that arrives after a quiet gap longer than the spin window waits for the sleep.
- HALT predicate: `ctl[K_SG_STATE]` is `SG_HALT` or outside 0..3 (fail closed), or the row's `CMD_SG_STATE` is
  `SG_HALT`. Only `OP_NEW` is checked; cancels, slow-path and reject rows are never blocked and go to `on_other`
  (counted when absent). The deadline compare is `now_mono > CMD_DEADLINE_MONO` with 0 meaning none, as
  `OrderAdapter.run`. The adapter re-checks HALT and the deadline before its own SDK call.
- `take_cmd` releases the slot in the same compiled call that copies the row, before the checks run. The checks read
  only the private copy, so a Python exception afterwards cannot hold a slot or hand a row out twice.
- Every taken NEW is settled once: dispatched; aborted as provably never sent (HALT, deadline, builder exception,
  `DispatchNotSent`, shutdown with the row still in the ring); or, after any other dispatcher exception, counted as
  `outcome_unknown` with no abort, so the ledger keeps `send_uncertain` and the exposure stays reserved.
- `PendingExposureLedger.abort_uncalled(key)` (`risk/pending_exposure.py`): `send_uncertain` to `terminal`, only
  with no ack, alias, deal, fill or amend; a repeat on an order already closed with no send evidence returns `None`
  (released exactly once); any other state faults and freezes the scope. It replays like `reject_unsent`.
  `docs/modules/pending-exposure-ledger.md` does not show this edge yet.
- Not done: expanding `OP_CANCEL_SIDE` into live order ids, and routing an adapter `NOT_SENT` outcome to the ledger.

W2 and TD measured with `scripts/roadmap/orderpath_latency.py --consumer-impl command` (3 runs x 100k NEW
after 10k warm-up, 2026-12-07, WSL2 guest, load average 8-12 on 20 logical CPUs shared with other agents, CPUs
2/4/6, no isolation; the numbers are an envelope across several batches, not a forecast). TD is the dispatcher's
`read_tsc()` minus `CMD_TAKE_TSC`: checks plus the order build plus the dispatch call.

| Config | W2 P50 | W2 P99 | TD P50 | TD P99 |
|---|---:|---:|---:|---:|
| command, gap 100 us (sleep regime) | 96-109 us | 309-423 us | 5.2-5.4 us | 23-25 us |
| command, gap 40 us (spin regime) | 4.6-5.1 us | 475-865 us | 4.4-5.0 us | 21-23 us |
| spin harness, gap 100 us | 0.29 us | 12 us | - | - |
| spin harness, gap 40 us | 0.28 us | 17-221 us | - | - |

W2 P50 in the sleep regime is the sleep (about the 100 us poll). In the spin regime a book's second NEW waits for the
first one's handling, which is the TD figure. The P99 tail sits where the consumer crosses from spin to sleep (the
run counters show 15-16 k idle sleeps per 110 k commands at gap 100 us). At a 20 us gap (one command per 10 us) the
consumer saturates and W2 queues. One batch of runs was invalid in both consumer modes because the kernel emitted
109996 of 110000 commands; that is the harness's own count check, not the consumer.

## Broker call pool

`OrderAdapter._run_blocking_call` runs every blocking SDK call (`place_order`, `cancel_order`, `update_order`, the open-order lister) on `BrokerCallPool` (`broker_worker.py`) instead of starting a `threading.Thread` per call. The thread start was about 100 us of a 213 us P50 window from risk evaluation to the SDK's `place_order` being entered (`scripts/roadmap/ledger_journal_latency.py`, baseline arm).

| Property | Behaviour |
|----------|-----------|
| Threads | Daemon threads blocked on one `queue.SimpleQueue` built at construction. Started on first use, or by `OrderAdapter.run()` (`prestart`, 2 threads). Extra threads exit after 30 s idle, down to 2. |
| Stuck call | An admitted call counts until it finishes, a call whose waiter timed out included. A thread is started whenever fewer threads are alive than calls are admitted, so no call waits behind one stuck in the SDK. |
| Lanes | NEW lane: `place_order` (not FORCE_FLAT), `update_order`, the lister; at most 32 admitted calls. SAFETY lane: `cancel_order`, CANCEL and FORCE_FLAT intents, the client's own `cancel_order` when called directly (HALT defensive cancel, `drain_and_cancel`); at most 16. Thread count is at most 48. |
| Refusal | A lane at its cap, a closed pool, or a refused thread start raises a `BrokerPoolRefused` subclass before the SDK is reached. `_call_api` books it as `order_local_reject_total{reason=broker_worker_saturated\|broker_worker_closed\|broker_worker_unavailable}`, logs `broker_worker_refused`, and returns `_GUARD_TIMEOUT` (the call was never made), so the existing paths release the strategy slot with feedback (`api_timeout`), count no circuit-breaker failure and register no phantom. |
| Timeout and cancellation | Unchanged: `asyncio.wait_for(..., HFT_API_TIMEOUT_S)` in `_call_api`, the `_TimeoutCancelled` guard for a call that timed out before reaching the SDK, `_on_late` for a late answer, `BrokerStallTracker` registration for the whole life of the call. |
| Results | Still delivered with `loop.call_soon_threadsafe`; the pool never touches an event loop. |
| Lost worker | A call whose delivery raised past the adapter's closure gets `BrokerWorkerDied` through its `reject` callback, the worker ends and `worker_deaths` counts it. `BrokerWorkerDied` subclasses `OrderOutcomeUnknownError` (matched by class name in `OrderAdapter._is_outcome_unknown`), so a mutating call that ends in it is booked as an unknown outcome with a phantom candidate and no retry, unlike a refusal, which never reached the SDK. The next admission starts a replacement. |
| Close | `OrderAdapter.close_broker_pool(timeout_ns)` (integer nanoseconds, default 5 s) refuses new calls, waits up to `timeout_ns` for admitted ones, then rejects every call that never started with `BrokerPoolClosed`. It blocks, so call it off the loop. `HFTSystem.stop_async` calls it after `drain_and_cancel` and before any broker logout. |

Log timing: `Placing Order` (info) and the pending-fill `order_id_map_set` (debug) used to be rendered inside the dispatch window, about 115 us with `configure_logging()`. `OrderAdapter._defer_log` queues them with the same event and fields (`t_ns` is still the registration time) and `_flush_deferred_logs` emits them right after the broker answer returns in `_call_api`, or when `_dispatch_to_api` exits on a path that never reached the broker. A crash while the broker call is outstanding loses the `Placing Order` line.

`utils/logging.py`: `credential_scrubber` memoises the per-key verdict (bounded, dropped if `_SENSITIVE_PATTERNS` is replaced) and skips a value regex only when it provably cannot match; output is identical to the previous implementation (`tests/unit/test_log_scrubber_equivalence.py`).

## Phantom-order tracking

A mutating call (place or update) that times out has an unknown outcome. The broker may still have accepted it.

- `_phantom_order_keys: dict[str, tuple[float, str]]` (adapter.py:479). Cap `_phantom_order_max = 1000` (adapter.py:481). Whether the cap gates eviction is NOT VERIFIED.
- Eviction: `_evict_stale_phantom_records(max_age_s=3600.0)` (adapter.py:1294; called at adapter.py:1180 and 5345).
- Expired-entry retention: `_EXPIRED_PHANTOM_RETENTION_S = 4 * 3600.0` (adapter.py:40, used at 2175).
- A NEW-order timeout is an unknown outcome, not a rejection. The comment at adapter.py:1120 says not to inflate `order_reject_total` there. `order_outcome_unknown_total` is referenced in 2 source files.
- Late-booking names present in source: `_late_place_reporter`, `_bind_late_trade`, `_release_unsent_phantom`, `release_stale_phantom_pendings` (3 files), `resolve_phantom_fill` (2 files), metric `phantom_bound_total` (2 files). The outcome each one books: NOT VERIFIED beyond the names.

## Broker order tokens (`custom_field`)

Every broker order carries a 6-character uppercase hex token that the broker echoes on order and fill reports and that `order_id_map` resolves back to the order key. A counter that restarted at 0 in each process could re-issue a token an earlier process already sent, so a late echo of the old order resolved to a new one. Tokens now come from a boot epoch persisted on disk (`order_token.py`).

- Layout: 24 bits as 6 uppercase hex digits, `epoch (6 bits) | sequence (18 bits)`. Shioaji `custom_field` allows 6 characters and Fubon `user_def` (`feed_adapter/fubon/order_codec.py`, `USER_DEF_MAX_LEN = 10`, `encode_user_def`) allows 1-10 ASCII letters or digits, so 6 uppercase hex digits satisfy both. Tokens stay hex; the Fubon alphabet is not used.
- Epoch: the persisted boot count modulo 64, stored in `order_token_epoch.json` beside the `HFT_ORDER_ID_MAP_PERSIST_PATH` file (no new variable). `persist_next_boot` takes an exclusive file lock, reads the count, writes the next one to a temp file, fsyncs it, renames it over the state file and fsyncs the directory. The first boot of an empty state directory is epoch 0, which issues `000000`, `000001`, ... as the old counter did.
- Where it runs: `boot_order_token_epoch` (adapter.py:3343) is called once from system startup (`_boot_order_token_epoch`, system.py:118, called at system.py:1204 before the order path starts). A caller that skips it (a script or a test) gets the same boot on its first token request. A second call never increments again.
- Capacity: 262,144 tokens per boot. The last 256 are a reserve for FORCE_FLAT, so NEW orders get 261,888 per boot. Tokens of the last 63 boots never repeat. Boot `n` and boot `n + 64` share epoch bits, so the state file also keeps the wall-clock time of the last 64 boots and a boot whose 64-boots-earlier twin is younger than 24 h (`ECHO_GUARD_NS`, the default `order_id_map` TTL) is refused; missing history for that twin is refused too. A candidate already in `order_id_map` is skipped whatever its epoch (the existing uniqueness check).
- Fail closed, never wrap (`_next_custom_field_token`, adapter.py:3354, returns None and logs `order_token_refused` with the reason):
  - `epoch_not_persisted`: the directory or file cannot be created, fsynced or renamed, or the state file is corrupt and younger than 24 h (it is left untouched, see Corrupt state file below). No token is issued while it holds; a restart retries.
  - `epoch_window_live`: 64 boots inside 24 h.
  - `sequence_exhausted`: NEW stops at 261,888 tokens; FORCE_FLAT may use the reserve; nothing is issued at 262,144. The sequence is never reset inside a boot.
  - `token_space_blocked`: more than `max(len(order_id_map) + 1, 16)` consecutive candidates were already mapped. The old fallback token built from `monotonic_ns` is gone, because it was not checked against live tokens.
- What is refused: a NEW is refused before any live-order state is created (adapter.py:4939), booked as a local reject with reason `order_token_unavailable` (`RejectionReason.ORDER_TOKEN_UNAVAILABLE`, so `order_local_reject_total{reason="order_token_unavailable"}` and the audit code `ADAPTER_ORDER_TOKEN_UNAVAILABLE`) and detail `order_token_unavailable`, and its gateway dedup entry and exposure reservation are released. A FORCE_FLAT is refused the same way (adapter.py:5215) when no token can be issued, including when the epoch is unusable. CANCEL and AMEND never ask for a token and are unaffected.
- Corrupt state file (`order_token.py`, `_recover_corrupt_state`): an unreadable or invalid `order_token_epoch.json` loses the boot history, so the allocator cannot know which epochs issued tokens in the last 24 h. The state file mtime is only the last boot START, so it does not bound the last issuance of a process that ran for days. A live allocator therefore touches a heartbeat file (`order_token_epoch.json.alive`, fsynced) once on the boot path before the first token is issued (the boot runs off the event loop) and then every `HEARTBEAT_INTERVAL_MS` (30 s) from a background thread, never from the event loop; its mtime bounds the last issuance to within `HEARTBEAT_SLACK_NS` (120 s). If the newest bound (state file mtime, or heartbeat mtime, each plus the slack) is at least 24 h (`ECHO_GUARD_NS`) old, no token of the lost history can be live: the file is renamed to `order_token_epoch.json.corrupt-<now_ns>` (never deleted, never overwritten; a numeric suffix is added on a name clash), a fresh history starts at boot 0 (epoch 0), and the event is logged `critical` (`order_token_epoch_state_quarantined`) and counted on `startup_warnings_total{component="order_token_epoch_quarantined"}`. If a bound is younger, the file is left in place, tokens are refused, the event is logged `critical` (`order_token_epoch_state_corrupt_recovery_deferred`, with `retry_at_ns` and `alive_ns`) and counted on `startup_warnings_total{component="order_token_epoch_recovery_deferred"}`; the allocator retries once the newest bound plus 24 h has passed, and a restart makes the same decision. The in-process retry runs on a worker thread (`next_token` never does file IO on the event loop): until it finishes `next_token` keeps refusing, and the next call applies the result. A live process on the same state directory keeps its heartbeat fresh, so another process cannot quarantine the file and restart the history under it; the exclusive file lock in `persist_next_boot` still gives every boot its own count. A restart already cancels every broker order before trading, so only the attribution of the old history is lost. If the file cannot be stat-ed or renamed, tokens stay refused. If the heartbeat cannot be written (`order_token_heartbeat_failed` is logged, at boot or later), `next_token` refuses with `heartbeat_not_written` until a write succeeds (the thread retries every `HEARTBEAT_RETRY_MS`, 1 s), so no token is issued while its bound is not advancing; CANCEL and AMEND are unaffected.
- Not verified against a broker: the 6-character Shioaji limit is taken from the vendor documentation and the old token format; the Fubon limit is the `USER_DEF_MAX_LEN` constant.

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

A rejected or failed NEW may already have reached the broker; its reservation and identity remain protected when the outcome is ambiguous. Repeated refusals must not release another order's pending slot. Market-order selection after exposure reservation requires special handling because its execution price is unbounded. The gateway's per-order exposure record is keyed on the idempotency key, or on `strategy_id:intent_id` (the admission order key) when the intent carries none (`gateway/exposure.py`, `order_key_for`), so every admitted NEW has a record and the admission retire hook releases it exactly once. A broker pool refusal retires its reservation with nothing filled (`_admission_refused_for_key`), without waiting on the fill ledger.

A NEW the worker drops locally (HALT skip, deadline) releases its gateway exposure by identity under `order_key_for` (`release_by_command`), keyed or not; the admission retire hook has already released the record of a command it retired, and `ExposureStore.release_exposure` remembers released keys (bounded by `HFT_EXPOSURE_MAX_ORDERS`) so its legacy notional fallback never subtracts one twice.

Unknown-terminal holds (`requery_unknown_terminals`): the broker listing runs off the loop, so after it returns only holds still UNKNOWN in the admission (`unknown_held`) are acted on, and `terminal_when_applied(..., broker_gone=True)` replaces an UNKNOWN hold but never lowers a target a status already fixed. A CANCELLED status's `order_quantity - cancel_quantity` is trusted only when `order_quantity` equals the admitted quantity of that command (`terminal_filled_qty(raw, admitted_quantity)`); otherwise the hold stays UNKNOWN. A hold whose broker order id is empty can never match a listing: after `_UNKNOWN_EMPTY_ID_MAX_LISTINGS` (3) listings it is handed to automatic restart recovery (`AutoRecoveryCoordinator.escalate`: HALT under the boot-recovery hold, cancel every working order, rearm on broker truth; bound with `set_restart_recovery`, otherwise a StormGuard HALT only) and re-listing stops; the reservation stays held until recovery re-arms, then retires as broker-gone. `set_restart_recovery` is not yet called by system startup.

Phantom matching (`_match_open_order`): a listed order with neither an echoed token nor a contract to compare (a Fubon `FubonOrderRecord` whose row echoed no `user_def`; its product code is not the trading symbol) holds the phantom's slot (`_AMBIGUOUS_MATCH`). A phantom is judged gone only when its token, or its broker id, is proven absent from the listing.
