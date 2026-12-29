# P0 unit 08 — StormGuard / Kill Switch

Each row is classified independently for the local check and production Python
path. Kernel `MET` requires the stated local target to have actually been run;
production `MET` requires evidence on the production Python path itself. The
local kernel checks below have narrower coverage than the service targets, as
described in each row. Earlier measurements are historical; no broker,
production host, shadow deployment, or CPU isolation was used. `NOT_MET`
identifies work still possible, including unproven zero-defect claims.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---|---|---|---|---|---|
| 本地 HALT 狀態生效 P99 | ≤10 μs | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit08_signal_bench.py --samples 1000000` | n=1,000,000; P50 249 ns, P99 322 ns, P99.99 13,303 ns | MET | NEEDS_PROD | Atomic one-way signal only; no StormGuard lock, callbacks, concurrent readers, broker, or service wiring. This is not end-to-end HALT latency. 2026-12-06: `raise_halt` previously stored 1 (`SG_WARM`) into the word the kernel reads, so NEW stayed allowed; it now raises `K_SG_STATE` to `SG_HALT` by atomic max (`tests/unit/hotpath/test_hotpath_money_safety.py`). Rerun with the same command: P50 247 ns, P99 478 ns, P99.99 18,066 ns. |
| HALT 後違規新增曝險 | 0 | `.venv/bin/python scripts/roadmap/unit08_exposure_probe.py` | 2026-12-13 enforce probe approved 1 of 2 sells against one long lot, final position 0 | NOT_MET | NOT_MET | StormGuard alone lacks aggregate reservations. The probe defaults to enforce. This is a local counterexample, not a broker fill. Explicit exemptions can also submit during HALT. The separate real-thread probe ran 10,000 submit/HALT races with zero gate failures: `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit08_race_probe.py --races 10000`. |
| Safety State Transition 覆蓋率 | 100% | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_state_transition_matrix.py` | 16/16 state endpoint pairs, including 12/12 distinct edges; 17 tests pass | MET | NOT_MET | Fixed four-state endpoint oracle; all 12 distinct edges fail when `_transition` is disabled. The matrix sets the initial state directly and does not cover all hold, hysteresis, concurrency, failure, or restart branches; production-wide coverage remains unproven. |
| 安全撤單指令遺失 | 0 | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_safety.py tests/unit/test_halt_canceller.py` | Queue-backpressure and drain scenarios tested | NOT_MET | NOT_MET | `cancel_all_live_orders` has no production caller; bounded tests do not establish broker delivery or survival of worker crash, cancellation, and shutdown. |
| Reduce-only 規則錯誤 | 0 | `.venv/bin/python scripts/roadmap/unit08_exposure_probe.py` | 2026-12-13 enforce probe approved 1 sell with 1 available lot, pending quantities (0, 0) after fill | NOT_MET | NOT_MET | With enforcement off, independent approvals can exceed the settled position. Exemptions and force-flat still need end-to-end assessment. Malformed quantities (fraction, string, null, bool) no longer qualify as position-reducing; the corresponding production-path regressions failed before the fix. Check: `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_reduce_quantity_types.py tests/unit/test_unit08_safety.py`. The quantity checks alone do not constrain exemptions. |
| Risk State Fault Injection | 10^8 | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit08_fault_model.py --cases 210000000` | 210,000,000 cases; 105,002,127 invalid-state injections; 0 mismatches; 1.802 s | MET | NEEDS_PROD | Independent fixed truth table over 32 gate combinations; four invalid state values. No service crashes, persistence failures, real concurrency, or broker faults. |
| Kill Switch 競態測試 | 10^9 | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit08_kernel_races.py --races 1000000000` | 1,000,000,000 races; 0 post-HALT failures; 1,087,549 pre-HALT observations; 187.278 s | MET | NEEDS_PROD | Two real threads test the standalone atomic HALT signal. The durable file latch and production submit path are separate. The 10^9 count predates the 2026-12-06 atomic-max `raise_halt`; after it, `--races 1000000` reported 0 post-HALT failures (the full 10^9 was not rerun). StormGuard transitions now reach the kernel word synchronously through `StormGuard.set_state_sink`. |
| HALT 原因可追溯率 | 100% | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_transition_order.py tests/unit/test_stormguard_transition_metric.py` | Ordered publication scenario tested | NOT_MET | NOT_MET | Audit can fail and reason labels are bounded; no complete end-to-end traceability denominator. |
| 重啟後 HALT 持久化恢復率 | 100% | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 timeout 100s uv run pytest -q -n 0 --no-cov tests/unit/test_boot_halt_does_not_restart_into_trading.py tests/unit/test_durable_manual_latches.py` | 41 cases completed; timeout (exit 124) | NOT_MET | NOT_MET | The generic in-memory `trigger_halt` does not itself persist every reason; no complete crash/restart campaign. The next supervisor case waits in asyncio; this sandbox rejects local socketpair send with EPERM, preventing the executor from reliably waking the event loop. The other 44 non-supervisor/non-reconciliation cases passed without a helper. With a temporary `/tmp/unit08_pytest_wakeup.py` helper that polls the event loop every 10 ms, `PYTHONPATH=/tmp UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 timeout 90s uv run pytest -p unit08_pytest_wakeup -q -n 0 --no-cov tests/unit/test_boot_halt_does_not_restart_into_trading.py tests/unit/test_durable_manual_latches.py` passed 56 cases; the helper is not a production fix or crash-recovery campaign. |
| 未授權自動解除安全限制 | 0 | `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_kill_switch_release.py tests/unit/test_unit08_manual_latch_race.py` | 6 tests pass; both no-token release and new-activation race failed before their fixes | NOT_MET | NOT_MET | `deactivate` requires a token and audited release; conditional manual release now serializes its condition with new activation. Audit failure retains the latch. Generic HALT can still recover after cooldown; automatic releases have policy conditions. Three additional production-path regressions pass: repeated timestamp activations of the kill switch and manual latch now carry random generation IDs, and default kill-switch release locks legacy paths against concurrent activation. Command: `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_manual_latch_generation.py tests/unit/test_unit08_kill_switch_generation.py`. Other interleavings, process crashes and complete service behavior remain unproven. |

The 10,000-race Python probe projected 93.04 hours for 10^9 iterations; the
kernel signal probe is not a substitute for those full Python-service races.
The constrained 1,600-case shadow comparison covers NEW orders with no
positions and reported zero mismatches; it does not establish full parity.

Additional production-path regressions, not sufficient to change the row
statuses above:

- An unreadable latch's shared marker cannot identify its generation. A stale
  marker used to release a later damaged kill-switch or manual-latch record;
  release now refuses such records, as well as parseable JSON missing required
  latch fields. Legacy kill-switch records containing a reason remain supported.
  An operator must investigate and repair damaged state before an audited
  release. The unreadable and malformed-record cases failed before their fixes
  and passed afterward: `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_unreadable_release.py`.
- A transition logger exception used to interrupt `trigger_halt` before marking
  outstanding dispatch tickets or firing the HALT callback. Logging now happens
  outside the state lock after those safety actions; a standard logging fallback
  reports failure. The regression failed before the fix and passed afterward:
  `UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run pytest -q -n 0 --no-cov tests/unit/test_unit08_halt_logging_failure.py`.
- The historical aggregate exposure counterexample concerns StormGuard alone.
  With the shared pending ledger, the same synthetic HALT probe admits one
  sell, settles at flat, and retires the reservation. The default engine
  setting is still off. Exemptions and broker recovery remain outside this probe.

The Python transition harness measured P50 30,716 ns, P99 105,590 ns,
P99.99 552,158 ns across 1,000,000 samples, while other local checks were
running:
`UV_CACHE_DIR=/tmp/unit08-uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit08_halt_latency.py --samples 1000000`.
It includes synchronous transition, metrics, and audit, but no callback,
competing transition thread, or broker. No target relaxation is inferred from
this local measurement.

## Local release and exposure checks, 2026-12-14

`.venv/bin/python -m pytest -q --no-cov tests/unit/test_unit08_latch_integrity.py tests/unit/test_reconciliation_latch_ends_when_books_agree.py tests/unit/test_admission_release_hooks.py`
passed 44 tests. Three reproductions showed a fresh mismatch stop inheriting
clean samples from before activation, during the broker query or before the
release lock. Reconciliation now captures the stop before each sample and
compares it under the release lock. Ambiguous JSON, invalid identities,
non-regular files and non-boolean approval cannot authorize automatic release.
The audit requires an actor and syncs the directory before removal.

`.venv/bin/python scripts/roadmap/unit08_exposure_probe.py` approved the first
of two sells against one long lot and finished flat with no pending quantity.
The probe now rejects three false successes reproduced with fault injection
(all declined, missing reservation, failed send marker). No broker was involved.
These checks leave both zero-defect targets open. They do not cover every
cooldown, failure during a system crash, or every dispatch path.

## HALT causes are durable and end one by one (2026-12-25)

Every `trigger_halt` reason opens a cause on disk, except those whose own durable record already
holds HALT. A restart restores all of them. Only the causes named in `risk/halt_causes.py` end
without a person, after the cooldown and consecutive healthy checks; the generic cooldown alone no
longer ends a HALT with an open cause. `tests/unit/test_halt_causes.py` covers restart, several
causes, a new trigger during a release, damaged records and failed writes. Causes and policies are
listed below; what an operator does is in the [operations lessons](../../runbooks/README.md#halt-and-re-arm).

### How each HALT cause ends

| `ends=` in `hft risk latches` | Causes | Released when |
|---|---|---|
| `auto` | `order_queue_full`, `risk_queue_full`, `event_bus_overflow`, `raw_queue_drops`, `md_worker_crash`, `reconciliation_unavailable`, `component_crash` | `HFT_STORMGUARD_HALT_COOLDOWN_S` passed since the last trigger, then `HFT_HALT_AUTO_RELEASE_HEALTHY_TICKS` (default 10) consecutive supervisor ticks found the fault gone |
| `day_roll` | `daily_loss` | the 05:00 roll, once the validator released its stop; `rearm` is refused |
| `reconciled` | `fills_lost`, `fills_delayed` | a person confirmed and positions are reconciled |
| `manual` | `recorder_data_loss`, `other_*` (crash loop, lost session lease, any reason not listed), any damaged record | a person confirmed |

A confirmation counts only for triggers before it. A feed gap or latency alone raises STORM, not HALT.
`store_unreadable` means the directory cannot be listed: repair it, then restart; it has no token.

`.venv/bin/python scripts/roadmap/unit08_halt_crash_campaign.py --cases 10000 --seed 77 --directory /dev/shm`
killed a writer with SIGKILL at random moments while a second thread synced, confirmed and released:
10,405 causes had to survive and all did, with their reasons, in HALT. The first version of the store
failed 41 of 1,000 such cases, because a trigger that met a running release returned before its record
was written. The campaign uses StormGuard and the cause store, not a whole engine, and SIGKILL keeps
the page cache, so losing power is untested. The persistence and release rows above keep their status.
No strategy is exempt from HALT or STORM (owner decision, 2026-12-26). The platform's own exits
(flattener, loss exit) close the account's net; `StrategyRunner` refuses a strategy's order that
carries their identity and reports `PLATFORM_EXIT_IDENTITY` to the strategy.

## What leaves during HALT, checked on every route (2026-12-26)

`tests/unit/test_order_exit_invariants.py` compares each route an order can take (worker, direct send, the queue
drains, typed and untyped) with the rules: during HALT a cancel, a FORCE_FLAT and a NEW that fits what its
strategy and the account can still close leave, and nothing else. Four defects it reproduced are fixed:

- A close passed every gate and was then dropped by the API worker, the supervisor's drains and
  `drain_and_cancel`. It is sent now, and a close sent during HALT is not cancelled by the next supervisor tick
  while it still fits. Orders that were working before HALT are cancelled as before.
- An AMEND was judged by the side it declared. The order it reprices decides now, also under STORM, reduce-only
  and broker back-pressure. HALT reprices nothing.
- A strategy could send an order under another strategy's name. The runner refuses it (`FOREIGN_STRATEGY_ID`).
- A kernel order's id fell in the range of the platform's exits, so the kill switch and the operator's flatten did
  not cancel it. The range ends at 2**31 now, and each kernel build starts above the ids of the one before.

A NEW the kernel queued before HALT is dropped, as the kernel sends nothing during HALT. A dropped NEW releases
its strategy's pending slot on every route. No broker was involved.

An independent review of that change found eight more defects, none of which let an opening order leave. Fixed, each
with a test in the same file:

- A close resting during HALT left the platform's flattener nothing to send, and it reported success.
  `cancel_all_for_symbols` now ends the resting orders first (up to 5 s), and a close that was not sent counts as failed.
- A close that outlived its HALT stays only for that HALT; the next one cancels it.
- The supervisor no longer sends a close past its deadline, and gives back the reservations of what it drops.
- A repeat of a live order, or an AMEND, that is dropped releases no slot, because it holds none.
- A direct send that raises ends as the worker's does: the slot is free, the lots count as unconfirmed.
- A second cause during HALT does not recall a close being sent.

A second review found ten defects in the way a flatten ends orders and reports. None let an opening order past the
HALT rule. Fixed, with tests in the same file:

- The flatten asked the broker for a cancel once, and waited up to 5 s for each order. It asks again every second, for
  all orders at once, within 5 s in total. An order that would not end makes the flatten fail (`RESTING_ORDERS`).
- Orders on a symbol without a position stayed, and a NEW still queued left after the flatten. Both end now.
- A position that closed during the wait counted as failed. Positions are read again after the orders ended.
- On a running adapter a refused FORCE_FLAT counted as sent, because it was only queued. It is sent at once now.
- `AutonomyMonitor` and `SessionGovernor` ignored a flatten that reported failures. They retry it as they retry an error;
  lots already on their way out are not sent twice.
- An error before the broker was asked counted as an order that may exist. Only an error from then on does.
- A dropped repeat of an order that timed out released the slot of the first.
- A refusal for an inactive certificate, or for a market order that needs IOC or FOK, never released its slot.

A third review of that fix found that the new retries could send a flatten three times: a FORCE_FLAT whose
`place_order` timed out left no record, so its lots looked free. Fixed, with tests in the same file:

- A FORCE_FLAT that timed out holds its lots as an unconfirmed NEW does, until the broker's late answer, its fill, or
  the TTL check. A late order is bound and not cancelled.
- Cancels that hang take at most half of the broker's safety lane, so the closes that follow find room, and one hung
  cancel no longer stops the others.
- A flatten waits for the reported fills of the orders it ended, also when it held nothing before.
- A HALT that ended after a failed flatten left the next HALT fewer tries.

Limit: without a broker listing of working orders, an unanswered FORCE_FLAT stops holding its lots after the TTL
(`_phantom_recovery_ttl_s`), and a flatten after that sends again.

Nine folders of scenario tests (`tests/chaos`, `tests/spec`, `tests/load` and others) ran in no CI job. Eleven of their
tests failed, ten of them because a stand-in had gone stale. The eleventh was a defect: at shutdown a recorder with an
empty queue was not woken, so the engine waited 65 s and the final flush had 2 s left. It is woken now. `make
test-scenarios` runs the folders as part of `make test-integration-ci`, and
`tests/unit/test_ci_runs_every_test_folder.py` fails when a folder with tests runs nowhere.
