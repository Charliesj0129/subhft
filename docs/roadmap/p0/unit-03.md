# P0 unit 03: Order Adapter / Gateway

**Partial; HOLD.** All measurements use synthetic local inputs. An independent
finite-state model is not a substitute for running the actual adapter, broker,
or concurrent callbacks. No model-only result is reported as a production
guarantee. Commands below use an offline uv cache in this sandbox.

Each row is classified separately: model and compiled-kernel results apply
only locally; production requires evidence from the production Python path.
Targeted tests do not establish zero defects or a complete lifecycle census.
Broker-dependent claims remain NEEDS_BROKER.

Owner decision C reclassification, reviewed 2026-12-01: the seven-column table
below contains one row for each of the 14 section 03 metrics. All rows were
reassessed separately for the local and production columns: model counts and
local timings meet only their stated local targets, the five incomplete safety
and tracing rows remain NOT_MET in both columns, and the two broker-dependent
rows remain NEEDS_BROKER. The recorded measurements are
from checkpointed earlier executions unless explicitly identified as this session;
targeted regressions are not treated as an exhaustive zero-defect count. Local
model counts and kernel timings are not evidence of production wiring. A targeted regression alone does not
establish a zero-defect or 100% census; those cells remain NOT_MET until the
missing production-path work and evidence are available. Historical commands
and measurements below are the executions recorded in earlier checkpoints.
The gateway latency harness now sends distinct keyed NEW intents and releases
the synthetic reservation outside the timed section after each dispatch.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
| --- | --- | --- | --- | --- | --- | --- |
| Order Lifecycle 模擬驗證 | 10^9 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_simulation.py --mode lifecycle --count 1000000000` | 1,000,000,000 model cases; 0 mismatches; 39.771 s; 25,144,210 cases/s | MET | NEEDS_PROD | Standalone reducer vs independent table; no exhaustive behavioral parity against production or complete lifecycle. |
| Timeout Fault Injection | 10^8 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_simulation.py --mode timeout --count 100000000` | 100,000,000 model cases; 0 mismatches; 3.006 s; 33,267,626 cases/s | MET | NEEDS_PROD | Logical timeout events only: the actual async broker failure boundary was not injected 10^8 times. |
| Cancel / Fill Race 測試 | 10^8 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_simulation.py --mode race --count 100000000` | 100,000,000 model cases; 0 mismatches; 2.593 s; 38,572,060 cases/s | MET | NEEDS_PROD | Two sequential event orders in a model, not actual concurrent broker callbacks or full fill accounting. |
| 重複實際下單 | 0 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_corrupt_dedup_snapshot.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_unit03_protected_dedup_eviction.py` | 89 passed in 2.37 s; targeted regressions only | NOT_MET | NOT_MET | Invalid or unreadable snapshots now block unknown gateway identities and retain the snapshot. A missing, empty, stale, or silently truncated-to-valid snapshot can still omit keys; snapshots are not crash-safe. Unkeyed NEW and AMEND bypass dedup to support StrategyRunner; non-gateway dispatch, legacy unprotected keys and broker outcomes remain limitations. |
| 未授權訂單 | 0 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_order_adapter_safety.py` | 16 passed in 4.90 s | NOT_MET | NOT_MET | No complete authorization audit, credential boundary test, or platform-wide proof. |
| 訂單狀態錯誤轉移 | 0 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_unit03_simulation.py tests/unit/test_second_terminal_releases_nothing.py` | 30 passed in 3.09 s | NOT_MET | NOT_MET | Local model and duplicate-terminal checks do not prove all runtime transitions. |
| 未知訂單狀態下違規新增曝險 | 0 | Historical check superseded; see continuation below | Age-based release can lose unknown orders with pending admission off | NOT_MET | NOT_MET | TTL is not terminal evidence: a live or unknown order can lose exposure and allow new risk. Untracked AMEND reserves its full new notional but does not establish the original order identity or its prior notional; unkeyed AMEND refusals cannot safely identify a rollback and may retain exposure. A reliable per-order lifecycle ledger and restart recovery remain future work. |
| Idempotency Check P99 | ≤100 ns | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_kernel_latency.py --samples 1000000` | P50 9.72 ns; P99 11.11 ns; P99.99 31.25 ns | MET | NEEDS_PROD | Unwired single-owner integer-key prototype, duplicate-hit only; no string mapping, persistence, eviction or concurrency parity. TSC is not serialized. Protected Python hit P99 measured 751 ns through the offline shadow harness. |
| Order Command Build P99 | ≤500 ns | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_kernel_latency.py --samples 1000000` | P50 51.38 ns; P99 57.63 ns; P99.99 585.34 ns | MET | NEEDS_PROD | Existing unwired Numba `write_cmd`, single thread and immediate slot reuse; no service or risk checks. TSC is not serialized. Existing Python command P99 previously measured 3949 ns. |
| 本地 Gateway Dispatch P99 | ≤1 μs | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_dispatch_shadow.py --samples 1000000 --shadow-cases 10000` | Kernel P50 74.45 ns; P99 87.67 ns; P99.99 7445.55 ns; 0 failures; shadow 10,000 cases, 0 mismatches | MET | NEEDS_PROD | Unwired single-owner NEW-only prototype with integer-key dedup, HALT, precomputed synthetic risk, notional limit and ring write; no AMEND/CANCEL, broker, recovery or production validators. Unserialized TSC; one key and ring slot reused. Shadow covers a subset with an accepting adapter and synthetic risk. Current Python gateway harness: 1M dispatches P50 6312 ns, P99 14961 ns, P99.99 266385 ns (`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_gateway_latency.py --samples 1000000`). |
| 終態確認後 Pending Slot 釋放 P99 | ≤100 μs | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_pending_latency.py --samples 1000000` | P50 4015 ns; P99 9337 ns; P99.99 137491 ns; 0 missing local releases | MET | NEEDS_PROD | `perf_counter_ns`; R47 `on_order` only, logging filtered; excludes callback-to-bus transport, queueing, and scheduling. |
| 未解決 Phantom Order（核對窗口結束） | 0 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_phantom_broker_lookup.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_per_symbol_rate_limiter.py` | 37 passed in 2.98 s | NEEDS_BROKER | NEEDS_BROKER | Fake-broker tests only; no authoritative broker reconciliation window observed. |
| 訂單生命週期因果追蹤率 | 100% | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_diagnostics_trace.py` | 20 passed in 1.39 s | NOT_MET | NOT_MET | Gateway uses sampled tracing and tracing can be disabled; no complete lifecycle census. |
| Broker Rate Limit 違規 | 0 | `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_phantom_broker_lookup.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_per_symbol_rate_limiter.py` | 37 passed in 2.98 s | NEEDS_BROKER | NEEDS_BROKER | Local tests do not establish broker-wide/session-wide limits or actual violation count. |

Status counts (14 metrics): kernel/local — MET 7, NOT_MET 5, NEEDS_BROKER 2;
production — NEEDS_PROD 7, NOT_MET 5, NEEDS_BROKER 2.

The model's correctness and fault-detection checks are runnable with
`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_unit03_simulation.py`. The complete
simulation counts above ran, but do not certify the production implementation.
The model's lifecycle calibration was 1,000,000 cases at 23,749,985 cases/s,
projecting about 42.1 s for 10^9; an earlier full run took 42.767 s.

The earlier unknown-order regression required retaining reservations after TTL.
That behavior is superseded by the continuation below: TTL releases reservations
even when broker state is unknown. Capacity and duplicate-reservation checks
remain, but confirmed-terminal release and restart recovery are not implemented.

The model and kernel have not been wired into the live Python services. Their
numbers must not be used as evidence that those services meet their targets.


The direct gateway regressions for an unknown NEW dispatch (returned failure or
exception) failed before this round: exposure was 0 instead of 1,000,000.
A decreasing AMEND regression also failed before the fix: exposure was 40
instead of 100. Failed AMEND dispatches now conservatively retain the increase.
These are targeted fixes, not proof of zero unknown-order exposure violations.
The adapter terminal callback does not distinguish a failed cancel from an
authoritative terminal order; releasing on that callback can understate risk.
Until identity and terminal outcome are carried through safely, reservations
remain until expiry, including for refused amendments; expiry may understate risk.

Offline shadow comparison (not wired into services):

- `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_idempotency_shadow.py --samples 1000000 --collision-every 0`: 0 mismatches; protected Python P50/P99/P99.99 242/751/21828 ns, kernel through Python 299/1188/32702 ns.
- `UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_idempotency_shadow.py --samples 100000 --collision-every 97`: 0 mismatches; protected Python P50/P99/P99.99 230/564/15183 ns, kernel through Python 295/599/17285 ns.

The former direct-slot kernel had 2,560 collision mismatches in this workload.
The bounded linear-probe kernel removes those mismatches here, but fails closed
after 128 probes even when another slot is free. Neither integer identity mapping
nor persistence, eviction, concurrency or broker recovery is validated here.
`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_unit03_order_gate_kernel.py`: 3 passed in 1.42 s, including the probe limit.

Break-probe: running the five new cases with the checkpointed versions of both
`gateway/service.py` and `gateway/exposure.py` gave `5 failed in 1.37s`; the
modified files were restored byte-for-byte and the targeted suite then passed.


2026-11-30 local production-path regressions: negative price or quantity in a
NEW could erase an unknown order's reservation before risk rejection. The
regression failed before the fix (2 failed, 1 passed); the exposure store now
rejects negative fields before mutation, while CANCEL/FORCE_FLAT bypass it.
This does not prove restart recovery or all unknown-order scenarios.

A dedup window could evict an in-flight key. Gateway regression before the
change sent the same CANCEL twice; non-gateway adapter regression lost the
original reservation. Both paths now retain the oldest in-flight record and
refuse new non-safety requests at capacity. Gateway permits new safety exits
without recording their key when the window is full; repeated such exits are
not deduplicated. Committed LRU entries still expire, unkeyed safety exits
still bypass dedup, and restart/broker behavior remains unproven.

The unkeyed gateway regression failed before this change (`4 failed, 4 passed`):
object and typed NEW/AMEND reached the adapter without a reservation identity.
That hardening was withdrawn: unkeyed NEW and AMEND dispatch as on main because
`StrategyRunner` emits empty keys. CANCEL and FORCE_FLAT remain available.
Unkeyed requests cannot be deduplicated or reliably matched to their
reservations; an unkeyed AMEND refusal may retain exposure because rollback
cannot safely identify the owner. The duplicate-order and unknown-exposure rows remain NOT_MET.
A stable identity at the producer, crash-safe pre-dispatch recovery, and
authoritative terminal reconciliation remain necessary.

Recovery and terminal identity gaps established by source inspection:

```text
GatewayService -> ExposureStore (memory only) -> adapter.execute
                         |
                         X process restart: reservation is lost

broker order -> ExecutionNormalizer -> OrderEvent(status, order_id)
             -> ExecutionRouter -> on_terminal_state(strategy_id, order_id)
                                    X operation/outcome no longer available
```

The normalizer can map an operation failure to FAILED, including failed cancels.
The existing callback therefore cannot authorize an exposure release by itself.
A crash-safe solution needs a durable reservation before any broker dispatch,
fail-closed startup recovery, and a confirmed terminal bound to the original
reservation; a periodic snapshot alone leaves a dispatch-to-snapshot crash gap.

The final focused local suite, including these regressions, executed:
`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov tests/unit/test_unit03_order_gate_kernel.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_negative_exposure.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_amend_unknown_exposure.py tests/unit/test_gateway_unknown_exposure.py tests/unit/test_gateway_exposure.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_exposure_coverage.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_unit03_simulation.py`
Result: 228 passed in 8.69 s. These checks are not proof of zero defects.

Latency and model runs overlapped with other local work; no CPU isolation was used.

Pre-dispatch failure regression: before the fix, command construction failure
left NEW and AMEND reservations at 3,000,000 and 2,000,000 instead of the
original unknown order's 1,000,000. NEW also received no rejection feedback
on risk evaluation or command construction failure. The two original build
cases failed before the fix; after the exposure cleanup was added, the two NEW
feedback cases failed (`2 failed, 2 passed` for build and `2 failed, 6 passed`
after adding evaluation). The eight object/typed, NEW/AMEND, risk/build cases
pass locally. Feedback is sent for NEW only; AMEND must not free a different
order's pending slot. These targeted cases do not establish zero violations.

This sandbox's standalone `asyncio.run(asyncio.to_thread(lambda: None))` timed
out after 8 seconds. Gateway service loop tests hit teardown timeout while
closing the default executor; their result is not counted as a pass.

After eviction of a committed dedup key, a repeated NEW can still be reserved
in ExposureStore. Previously its rejection feedback, including channel TTL
feedback, could free the original order's pending slot. Both object and typed
regressions failed before their respective fixes (2 failures each). The gateway
now checks the outstanding reservation before TTL or policy rejection and
before channel-expiry feedback. An unkeyed channel expiry also no longer emits
repeatable, unidentifiable feedback. This conservatively retains pending slots
when identity is unavailable and does not solve restart recovery.

An unpriced NEW could also bypass a full unknown-order exposure cap: object
and typed regressions both failed before the fix. Zero-price AMEND likewise
reached the adapter in both regressions before its fix. The gateway exposure
store now rejects zero-price NEW/AMEND and explicitly marked MKT/MKP NEW,
even when an indicative price is supplied; CANCEL and FORCE_FLAT remain
exempt. Four positive-price MKT/MKP regressions failed before that second
guard. This is an availability change for market NEW and unpriced AMEND. It
does not establish a universal
bound: non-gateway dispatch and restart recovery remain outside this fix.
The metadata-selected market-order adapter guard is described below.

Focused verification after these changes:

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_zero_price_exposure.py tests/unit/test_unit03_negative_exposure.py tests/unit/test_unit03_dispatch_kernel.py tests/unit/test_unit03_order_gate_kernel.py tests/unit/test_unit03_evicted_key_feedback.py tests/unit/test_unit03_rejection_feedback_safety.py tests/unit/test_unit03_missing_idempotency.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_command_build_failure.py tests/unit/test_unit03_amend_unknown_exposure.py tests/unit/test_gateway_exposure.py tests/unit/test_gateway_exposure_idempotent_release.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_order_adapter_safety.py
237 passed in 6.93s
```

The wider gateway suite did not finish: it displayed failures/errors and then
stalled in teardown, so it was interrupted and is not counted as passing.
`make check` passed lint, typecheck, discipline (non-blocking warnings), and
float-gate, but dependency-boundary failed: uv's default tool directory was
read-only; using a `/tmp` tool directory then failed because import-linter was
not in the offline cache. Test hygiene and agent docs checks passed separately.


## 2026-12-01 continuation and unit 07 interface

At that checkpoint, `IdempotencyStore.check_or_reserve_protected()` refused unseen
keys when full. The continuation below supersedes that capacity behavior. Both gateway and direct adapter suppress
repeatable pending-release feedback when capacity prevents reserving the key.
A duplicate in-flight adapter key no longer commits the original decision or
releases its pending slot. Before these changes, the two duplicate/eviction
regressions and two capacity-feedback regressions each failed; the targeted
commands and outputs are recorded in the session. This is process-lifetime
protection only: a window full of in-flight keys can stop new orders, rejected slots can remain
pending, the non-gateway window is memory-only, and restart recovery remains
unsolved. The legacy unprotected `check_or_reserve` still has LRU behavior.

Empty-key direct adapter rejection was tested and withdrawn: the current
`StrategyRunner` creates empty keys on both typed and object paths, so it
would block its NEW/AMEND orders. Ten broader adapter tests also failed before
withdrawal. The zero-defect cells therefore remain NOT_MET. The two-column
statuses above are unchanged; model counts and kernel measurements were rerun
in this session, with overlapping local activity and no CPU isolation.

Unit 07 reservation interface (unchanged): `ExposureStore.check_and_update`
and `check_and_update_typed` reserve notional under an order key;
`has_order(order_key)` checks that key; `release_by_order(order_key)` removes
its reservation exactly once and returns released notional, and
`get_exposure(account, strategy_id, symbol)` returns aggregate scaled notional.
`release_exposure` and `release_exposure_typed` handle local pre-dispatch
rejections. `expire_stale_orders` releases orders by age even if still unknown. The store
tracks notional, not per-side pending quantities: these methods alone cannot
implement a position quantity cap. State is in-memory and terminal callback
identity is not authoritative; do not use them as crash-safe position evidence.

Continuation checks:

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_unit03_missing_idempotency.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_rejection_feedback_safety.py tests/unit/test_unit03_evicted_key_feedback.py
113 passed in 5.52s
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_order_adapter_dedup.py tests/unit/test_unit03_gateway_inflight_capacity.py
17 passed in 2.04s
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 35s uv run pytest -q --no-cov -n 2 tests/unit/test_order_adapter_execute.py
33 passed in 3.17s
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 UV_TOOL_DIR=/tmp/codex-u03-tools make check
FAILED: import-linter was not found in the offline cache (dependency-boundary).
```

The broader adapter behavior/strategy-circuit-breaker/dispatch run failed:
`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 45s uv run pytest -q --no-cov -n 2 tests/unit/test_order_adapter_behavior.py tests/unit/test_order_adapter_strategy_cb.py tests/unit/test_order_adapter_dispatch.py --maxfail=1`
reported `1 failed, 9 passed, 1 error in 33.61s`; both failures were
`Timeout (>30.0s) from pytest-timeout` while shutting down the asyncio default
executor. This suite is not counted as passing.


## 2026-12-01 continuation: dedup reload and safety exits

The seven-column table above was reclassified against decision C: statuses are
unchanged; local simulations and targeted regressions do not prove the five
zero-defect/100% rows. The counts above still cover all 14 source metrics.

At the earlier checkpoint, when a persisted dedup window was reloaded with a smaller capacity,
`IdempotencyStore.load` now retains all loaded identities. Protected reservations
refuse unseen keys while the window is full, rather than forgetting old order
identities. The new gateway regression failed before the fix: after removal of
a retained pending record, the previously evicted `old` key reached the
adapter (`assert calls == []` failed). With the fix it does not. This is
availability-affecting: the number of loaded records can exceed the new limit,
and new protected keys remained blocked until space was available. This is
superseded below: committed records can now make room. The snapshot protects
only records actually persisted and loaded; clean-shutdown persistence is not
crash-safe, malformed records are skipped, and legacy unprotected
`check_or_reserve` can evict records.

A separate local probe found that a CANCEL or FORCE_FLAT whose key collides
with a previously committed NEW can be swallowed by the gateway dedup hit
before policy and adapter. Both object and typed cases reproduced this (four
failed cases). A trial that exempted CANCEL from gateway dedup failed three
existing concurrent-cancel tests by dispatching the same cancel twice, and was
withdrawn. FORCE_FLAT also needs duplicate-execution protection. This remains
NOT_MET and needs a safe intent-identity design; the probe is not retained as
a passing test.

```text
GatewayService._process_envelope
  -> dedup existing key -> cached decision -> return
                         X CANCEL / FORCE_FLAT never reach adapter
```

Current continuation verification:

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_dedup_reload_capacity.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_unit03_missing_idempotency.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_rejection_feedback_safety.py tests/unit/test_unit03_evicted_key_feedback.py tests/unit/test_gateway_exposure_idempotent_release.py tests/unit/test_unit03_zero_price_exposure.py tests/unit/test_unit03_amend_unknown_exposure.py
131 passed in 6.33s
```


## 2026-12-01 continuation: incomplete dedup snapshot investigation

A corrupt or unreadable persisted dedup snapshot allowed a NEW with an unknown
key to reach the adapter: the gateway regression reproduced `4 failed in 1.86s`
for invalid JSON, a non-object, an empty key, and a read error. A proposed
incomplete-load latch was withdrawn following independent review: it could
either send an exit twice in one process, or, after a follow-up, lose its exit
identity across restart. The latter was reproduced with a transient load error
and `dispatches_across_restart= 2`. No incomplete-load production fix or test
is retained. Do not claim that corrupt recovery is safe. A solution requires
durable pre-dispatch exit identity while keeping safety exits available and
maintaining crash-safe recovery of existing identities.

The 2026-12-01 model counts and four latency measurements in the table were
rerun in this continuation. They remain synthetic/local; the TSC measurements
are not serialized and the host was not CPU-isolated. The three simulations
ran 1,000,000,000 / 100,000,000 / 100,000,000 cases with 0 mismatches.
The five zero-defect/100% rows remain NOT_MET.


## 2026-12-01 continuation: metadata-selected market orders

With the gateway enabled, the adapter now refuses a NEW whose effective price
type is MKT/MKP after metadata lookup, before registering a live order or
calling the broker. It sends the normal pre-dispatch rejection feedback. The
gateway conservatively retains its reservation after the adapter returns False.
This guard applies only when `HFT_GATEWAY_ENABLED` was enabled at adapter
construction; safety exits do not enter this NEW branch.

Before the change, the MKT and MKP regression cases failed with `2 failed in
1.97s`: the duplicate `price_type` keyword raised TypeError before `_call_api`
was invoked. That failure did not prove a market order reached the broker.
The final regression also exercises synchronous `GatewayService` processing,
checks one feedback, no broker call, and retained exposure. Queued worker
execution and crash recovery are not established by these tests.

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_metadata_market_guard.py tests/unit/test_unit03_zero_price_exposure.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_dedup.py
45 passed in 4.17s
```

## 2026-12-02 continuation: protected dedup eviction

The checkpoint's `test_unit03_protected_dedup_eviction.py` was unverified and
failed on rerun: `2 failed in 2.28s`. A legacy reservation evicted a protected
or recovered key. `IdempotencyStore` now keeps an O(1) LRU index of only
unprotected legacy records. At that checkpoint protected reservations and loaded records could not
be evicted by a legacy caller; protecting an existing legacy record upgrades
it, and explicit release removes its index entry. At capacity the legacy
caller can receive `DEDUP_CAPACITY`; callers must handle that refusal. Loaded
in-flight records remain protected; committed loaded records are now evictable. No extra
durability is provided, and `release()` can still remove a protected key.

An older test expected reload to truncate the window, contradicting the prior
safety fix that retained all loaded records; it was changed to verify retention
and, at that checkpoint, capacity refusal. The two new mixed-LRU and upgrade/release cases cover
coexistence with legacy eviction. Neither these tests nor this change proves
zero duplicate orders or resolves corrupt snapshots and crash recovery.
Against the checkpointed `dedup.py` loaded only in a temporary pytest plugin,
all four cases failed (`4 failed in 1.00s`); the working source was not changed
for that break-probe.

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_protected_dedup_eviction.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_unit03_dedup_reload_capacity.py tests/unit/test_unit03_missing_idempotency.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_rejection_feedback_safety.py tests/unit/test_unit03_evicted_key_feedback.py tests/unit/test_gateway_exposure_idempotent_release.py tests/unit/test_unit03_zero_price_exposure.py tests/unit/test_unit03_amend_unknown_exposure.py
186 passed in 6.99s
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_protected_dedup_eviction.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_exposure_coverage.py
78 passed in 2.71s
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_idempotency_shadow.py --samples 1000000 --collision-every 0
path=python_store samples=1000000 p50_ns=195 p99_ns=383 p99.99_ns=15676
path=kernel_python_call samples=1000000 p50_ns=309 p99_ns=423 p99.99_ns=18752
scope=offline_integer_keys mismatches=0 capacity_refusals=0 collision_every=0
```

This local shadow timing measures duplicate hits only, was not CPU-isolated,
and is not an end-to-end production latency measurement.

The broader adapter behavior/strategy-circuit-breaker/dispatch suite again
reported `1 failed, 9 passed, 1 error in 34.00s` at asyncio executor shutdown.
The standalone `asyncio.run(asyncio.to_thread(lambda: None))` also timed out
after 8 seconds in this environment; the broader suite remains unverified.
The local socketpair was created, but its `send` failed with `PermissionError:
[Errno 1] Operation not permitted`; asyncio relies on that wakeup mechanism.
Dependency-boundary remains blocked because import-linter is absent from the
offline cache. The scoreboard status counts remain unchanged.

## 2026-12-02 continuation: amend rollback identity

Re-running `tests/unit/test_gateway_unknown_exposure.py` without coverage
reported `1 failed, 3 passed`: an AMEND targeting an untracked order returned
`AMEND_ORIGINAL_UNTRACKED` when the reservation table was full. Both reasons
reject the request; the full-table reason now takes precedence under the same
lock. A tracked AMEND can still use its existing slot at capacity.

Two new object/typed regressions also reproduced an exposure undercount: after
two overlapping amendments reserved 200 and then 300, an old rejection
released the newer delta and left 200. Before the fix both cases failed with
`assert 200 == 300`. The exposure store now records the last amendment's key
per target and only rolls back a matching, nonempty key and exposure bucket.
Unidentifiable or superseded rejections retain the reservation, potentially
blocking further orders. Identity reuse, crash recovery and external broker
ordering are not established by these unit tests. Two older tests calling the
private rollback method were updated to pass the amendment key explicitly.

```text
ExposureStore: original=100 -> amend-1=200 -> amend-2=300
  -> stale rollback amend-1 -> retain 300
  -> NEW 100 -> GLOBAL_EXPOSURE_LIMIT
```

The targeted command in the table passed 106 tests. A wider gateway, adapter,
exposure, and dedup run passed 307 tests in 9.80 s. `make check` passed lint,
typecheck, discipline (1,145 non-blocking warnings), and float-gate, then
failed at dependency-boundary because import-linter is absent from the offline
cache. `make test-hygiene-check` passed with nine existing advisory cases.
`make agent-docs-check` reported zero errors and one tolerated known drift.
The executor problem also reproduced this session:
`UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 8s uv run python -c 'import asyncio; asyncio.run(asyncio.to_thread(lambda: None)); print("asyncio executor: OK")'`
exited 124 without output. The earlier executor-dependent adapter suite was
therefore not counted as passing.

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_gateway_unknown_exposure.py tests/unit/test_unit03_amend_rollback_identity.py tests/unit/test_unit03_untracked_amend_exposure.py tests/unit/test_gateway_exposure.py tests/unit/test_exposure_coverage.py tests/unit/test_gate3_exposure_key_contract.py tests/unit/test_unit03_amend_unknown_exposure.py tests/unit/test_gateway_exposure_idempotent_release.py tests/unit/test_unit03_zero_price_exposure.py tests/unit/test_unit03_negative_exposure.py tests/unit/test_unit03_gateway_unknown_dispatch.py tests/unit/test_unit03_dispatch_outcome_unknown.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_unit03_rejection_feedback_safety.py tests/unit/test_unit03_evicted_key_feedback.py tests/unit/test_unit03_missing_idempotency.py tests/unit/test_unit03_command_build_failure.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_unit03_protected_dedup_eviction.py tests/unit/test_unit03_dedup_reload_capacity.py tests/unit/test_order_adapter_safety.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_timeout_dedup.py
307 passed in 9.80s
```

`release_by_order` is only called from exposure rejection handling in the
current source; it is not wired to terminal callbacks. Adapter order keys are
`strategy_id:intent_id`, whereas gateway reservations use idempotency keys.
The adapter also treats several cleanup events as finished without proving a
broker terminal. A safe terminal release requires authoritative identity and
terminal-state mapping; the current tests do not establish that mapping.

## Continuation: intake capacity and temporary exposure expiry

Committed dedup decisions are evicted in least-recently-used order when the window is full;
reserved, unresolved protected keys remain in the window. A queued gateway
command stays reserved until the adapter records its result. Ambiguous failures
stay reserved. Explicit snapshots remain non-crash-safe and an incomplete
recovery still blocks new keys.

`expire_stale_orders` again releases by monotonic age, matching commit
`ea339ae85`. This prevents exposure and tracked-order capacity from filling
permanently, but may release a live or unknown broker order and understate risk.
The unknown-order exposure metric above is NOT_MET locally and in production.
This is temporary: the later per-order lifecycle ledger must connect authoritative
fill/cancel outcomes and recovery before that metric can be met.

A metadata-selected market NEW rejected in the adapter releases its own gateway
reservation by command identity. An old queued command cannot release a newer
reservation that reused the same key. Other unknown dispatch outcomes retain
their reservations until the age-based expiry.

## 2026-12-02 continuation: pre-dispatch NEW failure replay

When risk evaluation or command construction raised, the gateway released
the dedup key and emitted NEW rejection feedback. Replaying that same NEW
could emit the feedback again and release another order's pending slot. Four
new object/typed and evaluation/build cases failed before the fix (`4 failed
in 1.96s`). A later break-probe loaded the checkpointed gateway into an
isolated pytest process: all four cases failed specifically because a second
feedback was queued (`4 failed in 2.10s`); it did not modify the working source.
The gateway now commits a rejected identity before emitting that
feedback, while still releasing the pre-dispatch exposure reservation and
re-raising the exception. AMEND and exit identities retain their previous
retry behavior. A failed NEW cannot be retried with that same identity during
the lifetime of the retained record; a new attempt needs a new identity and
its own pending slot. A full rejection queue or absent sink can still leave
the pending slot stuck. This in-memory record does not solve crash recovery.

```text
NEW -> risk/build exception -> release exposure -> commit rejected key
    -> pending rejection feedback -> replay -> dedup hit (no feedback)
```

The original adapter suite again timed out without a workaround (`1 failed,
10 passed, 1 error in 34.81s`, executor shutdown). A temporary pytest plugin
at `/tmp/unit03_asyncio_pipe_plugin.py` replaced asyncio's socketpair wakeup
with a nonblocking local pipe solely for these tests. Under that modified
test environment, the previously interrupted adapter suite passed 35 tests.
The gateway suite initially exposed one test expecting the old retry behavior,
one stale reservation-counter expectation, and two mocked exposure stores
whose unconfigured `has_order()` returned a truthy mock; after aligning those
tests with the actual safety behavior it passed 94 tests. The plugin is not a
production change, and its result does not prove the default sandbox wakeup.

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run pytest -q --no-cov -n 2 tests/unit/test_unit03_command_build_failure.py
12 passed in 1.97s
PYTHONPATH=/tmp UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 90s uv run pytest -p unit03_asyncio_pipe_plugin -q --no-cov -n 2 tests/unit/test_order_adapter_behavior.py tests/unit/test_order_adapter_strategy_cb.py tests/unit/test_order_adapter_dispatch.py
35 passed in 2.99s
PYTHONPATH=/tmp UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 90s uv run pytest -p unit03_asyncio_pipe_plugin -q --no-cov -n 2 tests/unit/test_gateway_service.py tests/unit/test_gateway_service_coverage.py tests/unit/test_gateway_service_coverage2.py
94 passed in 3.19s
```

The five zero-defect/100% rows remain NOT_MET: these regressions do not
establish an exhaustive production census. The status counts remain kernel
MET 7 / NOT_MET 5 / NEEDS_BROKER 2 and production NEEDS_PROD 7 / NOT_MET 5 /
NEEDS_BROKER 2.

## 2026-12-02 continuation: incomplete dedup snapshot recovery

Previously, malformed, unreadable or semantically invalid snapshot records
were skipped, permitting a forgotten identity to be dispatched again. Before
the change, the new regression command reported `6 failed in 1.91s`; the
gateway test dispatched both NEW and CANCEL where only CANCEL was expected.
The store now latches incomplete recovery for its lifetime, retains valid
records, refuses unknown keys using the existing `DEDUP_CAPACITY` path and
does not overwrite the damaged snapshot. The gateway's existing capacity
handling permits CANCEL and FORCE_FLAT without a new dedup reservation and
does not emit repeatable rejection feedback for refused NEW requests.
Blank lines, invalid fields, duplicate keys, a missing final newline and
partial read errors also latch recovery. Recovery requires an operationally
verified snapshot and a new store; reloading the same instance does not clear
the latch. The refusal trades availability for safety and may leave pending
slots occupied. It does not detect a missing file, empty snapshot, a snapshot
truncated at a valid record boundary, or records never persisted before a
crash. Nor does it cover paths bypassing the gateway.

```text
dedup.load -> incomplete snapshot -> latch recovery failure
  -> GatewayService NEW -> DEDUP_CAPACITY -> no dispatch or feedback
  -> GatewayService CANCEL / FORCE_FLAT -> exit path remains available
  -> dedup.persist -> no overwrite of snapshot
```

The table command above includes the 11 new cases. The earlier checkpoint's
adapter and gateway suites plus the latest command-build regression were
re-run under the same temporary asyncio pipe plugin: `141 passed in 4.20s`.
A broader run with that workaround reported `246 passed in 5.69s`:

```text
PYTHONPATH=/tmp UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 90s uv run pytest -p unit03_asyncio_pipe_plugin -q --no-cov -n 2 tests/unit/test_unit03_corrupt_dedup_snapshot.py tests/unit/test_gateway_dedup.py tests/unit/test_gateway_dedup_coverage.py tests/unit/test_gateway_dedup_exposure_coverage.py tests/unit/test_unit03_protected_dedup_eviction.py tests/unit/test_unit03_dedup_reload_capacity.py tests/unit/test_unit03_gateway_inflight_capacity.py tests/unit/test_gateway_service.py tests/unit/test_gateway_service_coverage.py tests/unit/test_gateway_service_coverage2.py tests/unit/test_order_adapter_behavior.py tests/unit/test_order_adapter_strategy_cb.py tests/unit/test_order_adapter_dispatch.py tests/unit/test_unit03_command_build_failure.py
```

The protected hit path was also measured separately, with no kernel changes:

```text
UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 uv run python scripts/roadmap/unit03_idempotency_shadow.py --samples 1000000 --collision-every 0
path=python_store samples=1000000 p50_ns=197 p99_ns=555 p99.99_ns=17101
path=kernel_python_call samples=1000000 p50_ns=285 p99_ns=1010 p99.99_ns=24340
scope=offline_integer_keys mismatches=0 capacity_refusals=0 collision_every=0
```

This hit-only shadow timing does not measure recovery or establish the Python
P99 target. `make check` passed lint, typecheck, discipline and float-gate,
then failed at dependency-boundary: the default uv tool directory is
read-only. With `UV_TOOL_DIR=/tmp/codex-u03-tools`, the dependency check still
failed because import-linter is not in the offline cache. Separately,
`make test-hygiene-check agent-docs-check` passed (nine existing advisory
tests without assertions; one tolerated known docs drift). Ruff check and
format check passed for both touched Python files. No full CI or broker test
was run. Counts remain kernel MET 7 / NOT_MET 5 / NEEDS_BROKER 2 and
production NEEDS_PROD 7 / NOT_MET 5 / NEEDS_BROKER 2.

An expanded run initially reported `3 failed, 466 passed in 9.79s`. Three
older tests still expected pre-checkpoint behavior: accepting unkeyed NEW,
counting a reserved order as an ordinary dedup hit, and releasing exposure
after an adapter boolean refusal. They now assert the current fail-closed
behavior, including a distinct second identity blocked by the exposure cap.
No production behavior changed for these test corrections. The complete
expanded command was re-run:

```text
PYTHONPATH=/tmp UV_CACHE_DIR=/tmp/codex-u03-uv UV_NO_SYNC=1 UV_OFFLINE=1 timeout 120s uv run pytest -p unit03_asyncio_pipe_plugin -q --no-cov -n 2 tests/unit/test_unit03_*.py tests/unit/test_gateway*.py
469 passed in 9.56s
```

This uses the temporary local pipe workaround described above, not the
unmodified sandbox event loop. The repository-wide test hygiene check passed
again after those test corrections; the same nine advisory cases remain.


## Gateway review regression follow-up

Empty-key NEW and AMEND requests again follow the baseline path and therefore have no
idempotency or identity-based reservation guarantee. An AMEND whose original
reservation is unknown again reserves its full new notional, subject to the
existing limits and reservation capacity. This is not proof of the original
order's notional, particularly for a reduction. The duplicate-order and
unknown-exposure metrics remain NOT_MET in both columns.

Known local adapter refusals resolve keyed gateway decisions and reservations;
coalesced or priority-preempted commands are also resolved locally. Unkeyed
AMEND refusals and superseded AMENDs may conservatively retain exposure when
rollback ownership cannot be established. Unknown broker outcomes remain
reserved. Committed dedup hits refresh LRU order. At symbol capacity, the
limiter reclaims the least-recently-recorded expired window before rejecting a
new symbol.

## 2026-12-13 pending admission integration

The historical expiry findings describe the legacy path. Pending admission
defaults to off. When enforced, the [shared ledger](../../modules/pending-exposure-ledger.md)
holds unknown outcomes and disables age-based release of gateway exposure.
The order adapter refuses unreserved, reused or changed NEW commands. Only
one attempt is allowed after durable confirmation. `make harness-check`
exercises an uncalled cancellation, writer failure, post-wait gate changes
and release on applied fills. These tests use a broker double and cannot
attest to broker-side idempotence or recovery after restart.

## Gateway restart and order ownership

Gateway bootstrap claims a session under the snapshot lock before dispatch.
Clean shutdown publishes the JSONL snapshot and its SHA-256 manifest. A stale
writer cannot replace the current session. A crash, torn file, missing member
of the pair, disabled persistence or unverified legacy snapshot holds new
risk, including intents without keys. The capacity hold still permits cancels
and force-flat requests through the remaining controls.

For upgrades, preserve both files and reconcile legacy or interrupted sessions
against authoritative orders before authorizing a new session. Offline legacy
reads remain available. There is no automatic release or migration. Simultaneous
loss of both files is indistinguishable from a fresh installation. The manifest
does not authenticate a writer or detect a rollback of both files together.

Rejected cancel and amend operations keep the original reservation in both
normal routing and shutdown. A later confirmed cancellation releases it once.
The harness exercises a child process exiting before shutdown, checksum and
write failures, competing writers and rejected operations. These cases cannot
establish the complete broker population or the zero-defect targets.

## Local broker adapters on 2026-12-14

`uv run --no-sync python -m pytest -q --no-cov tests/unit/test_fubon_open_orders_probe.py tests/unit/test_shioaji_list_open_orders.py tests/unit/test_auto_recovery_fubon.py tests/unit/test_fubon_open_orders.py tests/unit/test_order_adapter_dedup.py tests/unit/test_order_adapter_timeout_dedup.py tests/unit/test_per_symbol_rate_limiter.py`
passed 127 tests in 32.24 seconds. The tests used broker stand-ins, including
scripted Fubon order statuses and a mocked Shioaji listing. No broker login
or order operation was performed. The phantom and rate-limit rows still
require authoritative end-of-window open orders and broker-wide request and
rejection counts for the same sessions.
