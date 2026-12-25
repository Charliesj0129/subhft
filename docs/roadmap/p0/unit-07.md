# P0 unit 07: Risk Engine — local evidence

Each of the 13 section 07 metrics is classified independently under owner
decision C on 2026-11-30. Kernel and production are separate columns; production
zero-defect and 100% rows require the actual service path, not a model. The
kernel checks below cover their stated domains only; they do not imply complete
production rule coverage. No kernel is wired into the service by these measurements. No broker, network,
or production host was contacted. The Numba grid uses an independent arithmetic
oracle over nine finite dimensions, not the entire set of production rules. The
latency timer is non-serialized TSC, calibrated against `perf_counter_ns`, and
includes timer overhead; scheduling and reordering limit interpretation.

Reclassified row by row against all 13 section 07 targets and owner decision C
on 2026-12-01; the measurements below are from the checkpointed earlier rounds
except for the kernel grid, worst-fill, and scenario commands rerun in this
round. Local MET
means only the measured domain in the row, never service-wide correctness.
The local kernel met all three latency ceilings and the throughput floor
in three runs pinned to CPU 0 with CI stopped. Earlier shared-load failures
remain recorded below. Fail-closed behavior and configuration authorization
remain locally NOT_MET.
Kernel status counts: MET 11, NOT_MET 2. Production status counts: MET 0,
NOT_MET 6, NEEDS_PROD 7. Production is NOT_MET where the actual Python safety
path is incomplete or its target remains unproven, and NEEDS_PROD where
deploying or wiring the measured work is still necessary. No production row is
MET. The risk kernel latency,
full rule grid, worst-fill and scenario measurements were rerun on 2026-12-01.
In particular, the default assembly leaves the gateway disabled; its exposure
store currently tracks notional rather than directional quantities. Its optional
gateway reserves before invoking risk, so a pending snapshot must exclude the
candidate already reserved in that path. Neither assembly currently provides a
complete pending-order lifecycle to the position limit validator.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---:|---|---|---|---|---|
| Risk Evaluation P50 | ≤100 ns | `taskset -c 0 python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 55.25, 55.25, 64.80 ns | MET | NEEDS_PROD | CPU 0, CI stopped, three local runs on 2026-12-14. Unwired kernel only. See shared-load results below. |
| Risk Evaluation P99 | ≤1 μs | `taskset -c 0 python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 78.44, 57.97, 82.53 ns | MET | NEEDS_PROD | CPU 0, CI stopped, three local runs on 2026-12-14. Unwired kernel only. See shared-load results below. |
| Risk Evaluation P99.99 | ≤5 μs | `taskset -c 0 python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 2.543, 2.562, 1.382 μs | MET | NEEDS_PROD | CPU 0, CI stopped, three local runs on 2026-12-14. Unwired kernel only. See shared-load results below. |
| 模擬風控決策吞吐量 | ≥10M/s | `taskset -c 0 python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 14,181,032, 14,433,409 and 12,113,076 decisions/s | MET | NEEDS_PROD | CPU 0, CI stopped, three local runs on 2026-12-14. Unwired kernel only. See shared-load results below. |
| 違規訂單漏放 | 0 | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 0 leaks among 999,685,641 illegal grid cases | MET | NOT_MET | Oracle and kernel agree on all 1,000,000,000 cases. Grid excludes other rules, lifecycle and integrations; zero production leaks unproven. |
| 合法訂單誤判率 | ≤0.0001% | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 0/314,359 legal grid cases, 0% | MET | NOT_MET | The enumerated grid is not a representative legal-order population. |
| Risk Rule Combination Tests | 10^9 | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 1000000000` | 1,000,000,000 cases; 0 mismatches; 41.554 s | MET | NEEDS_PROD | Full count executed against an independent oracle for the enumerated grid only; not proof of all production rule combinations. |
| 未確認訂單曝險納入率 | 100% | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python scripts/roadmap/unit_07_worst_fill.py` | 1,835,008 local cases, 64 fill subsets each, 0 mismatches | MET | NOT_MET | Model includes supplied pending buys and sells; it does not maintain lifecycle state. Default RiskEngine still approves both unfilled buys. Optional read-side pending snapshot is not wired to production and depends on atomic external reservation and position updates. Partial fills, cancels, restarts and broker reconciliation remain unresolved. |
| 最壞成交情境曝險計算率 | 100% | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python scripts/roadmap/unit_07_worst_fill.py` | 1,835,008 cases, 64 fill subsets each, 0 mismatches | MET | NOT_MET | Local single-symbol independent-fill model only; production does not feed it pending buy/sell lots or integrate fill lifecycle. Int64 overflow: `worst_fill_position` returns S_OVERFLOW, which `risk_decide_new` (P5) turns into an R_OVERFLOW reject instead of a slow path. |
| Fail-closed 正確率 | 100% | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync pytest -q -n 2 tests/unit/test_roadmap_07_reload_snapshot.py tests/unit/test_roadmap_07_reload_failure.py tests/unit/test_risk_config_reload.py tests/unit/test_risk_engine_behavior.py tests/unit/test_roadmap_07_fast_gate_startup.py --no-cov --tb=short` | 54 passed; full dependency coverage unproven | NOT_MET | NOT_MET | Enabled FastGate startup failures now abort; invalid boot thresholds abort and overlapping reloads block opening orders. Other failure modes remain unproven. |
| 未授權風控設定修改 | 0 | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync pytest -q -n 2 tests/unit/test_roadmap_07_reload_snapshot.py tests/unit/test_roadmap_07_reload_failure.py tests/unit/test_risk_config_reload.py tests/unit/test_risk_engine_behavior.py tests/unit/test_roadmap_07_fast_gate_startup.py --no-cov --tb=short` | 54 passed; one caller-alias mutation blocked; no authorization check on reload | NOT_MET | NOT_MET | Snapshot isolation is not authorization. Local reload has no caller authentication; production host authorization and repository controls are unverified. |
| 即時風險情境計算 | 100K/s | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python -u scripts/roadmap/unit_07_scenario_kernel.py --scenarios 100000 --positions 20 --samples 10000000` | 11,557,339 scenarios/s; 100,000 vector-oracle and 1,000 Python comparisons, 0 mismatches | MET | NEEDS_PROD | Offline 20-position Greek Taylor approximation with post-shock deltas; no runtime integration. |
| Monte Carlo Risk Simulation | 10M/s | `UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python -u scripts/roadmap/unit_07_scenario_kernel.py --scenarios 100000 --positions 20 --samples 10000000` | 30,665,230 samples/s; 10,000,000 vector-oracle and 1,000 Python comparisons, 0 mismatches | MET | NEEDS_PROD | Includes random generation and Numba P&L; independent normal shocks and Greek Taylor approximation, not full repricing. |

## Safety and operational limits

With `HFT_RISK_FAST_GATE=1`, import and initialization errors now abort engine
construction rather than silently disabling the gate and its kill-switch check.
The three new failure cases produced `3 failed, 1 passed` before the change;
the focused suite above passed afterward. This does not prove availability or
persistence of the shared kill switch itself.

The watcher callback copies the submitted risk configuration before applying
it. Previously, changing a nested per-strategy limit through the caller's old
dictionary changed the active limit without a reload; the new regression
approved the over-limit order before the fix and passed afterward. This does
not authenticate the callback, protect other in-process references, or guarantee
an atomic snapshot against concurrent mutation during copying.

When an optional pending provider is supplied, risk validators, the FastGate
exemption, StormGuard's risk-side recheck, and DLQ cover classification now
include outstanding same-side covers before granting a reduce-only exemption.
Six long/short NORMAL/STORM/HALT cases previously approved an order after an
outstanding cover could consume its position. The test also compares 896
states with enumeration of all prior pending fill quantities. The provider must
exclude the candidate order, including DLQ replay candidates, and be synchronized
with positions and reservations; this is still not wired into the default
assembly and does not solve the lifecycle.

At boot, exceptions while detecting or applying StormGuard thresholds now abort
`RiskEngine` construction instead of silently using defaults. A real invalid
`latency_warm_us` regression failed before the fix with `DID NOT RAISE` and
passes afterward. Concurrent reload requests now invalidate the active
generation and keep opening orders blocked until a successful retry; the
two entry-point regressions both previously returned `OK` on an order against
an outdated limit. CANCEL remains permitted. A missed concurrent request still
needs an operator or caller to retry; there is no automatic reload queue.
In the preceding checkpoint, the unit 07 suite produced 205 passes and the existing
default-assembly pending-exposure regression failed (`assert 2 == 1`):
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync pytest -q -n 2 tests/unit/test_roadmap_07*.py --ignore=tests/unit/test_roadmap_07_default_assembly.py --no-cov --tb=short`.
The explicit shell-expanded file list still included that test despite the
`--ignore` option.

The daily-loss stale-mark grace period is bounded by both wall and monotonic
elapsed time; a future wall timestamp also invalidates it. Before the change,
the first two cases in `tests/unit/test_roadmap_07_loss_clock.py` failed because
`RiskEngine.evaluate` approved an opening order despite losses exceeding the
hard limit. The same tests now pass and verify that CANCEL remains available.
Falling back to the raw PnL sum can count a realized loss twice until the next
mark arrives and therefore conservatively trigger HALT. This change does not
prove complete freshness or atomicity of the PnL inputs.
An opening intent with a missing price now produces `INVALID_PRICE_TYPE`;
before the change it raised `TypeError` in `PriceBandValidator.check`.
`tests/unit/test_roadmap_07_missing_price.py` also checks that a cancellation
without a price remains allowed. This covers one malformed input, not all
fail-closed behavior.
An ad hoc 100,000-call Python `DailyLossLimitValidator.check` comparison in
the stale-mark branch measured previous/current P50 1,003/1,191 ns and P99
1,199/1,501 ns; timer overhead and machine noise are included. This is not the
million-sample kernel benchmark or a production latency acceptance test.

The delayed-order replay path now reruns `RiskEngine.evaluate` for opening
orders, including failed reload, FastGate and optional Greeks checks. Before the
change, `tests/unit/test_roadmap_07_dlq_revalidation.py` failed all three cases:
each order entered the output queue despite the current risk gate rejecting it.
The new tests exercise the actual DLQ drain and rejection feedback. This closes
those cases only; a state change between revalidation and dispatch and pending
fill lifecycle remain integration risks.

When Greeks limits are enabled, unavailable or non-finite provider data and
invalid limit values now reject opening orders. A reload also reconstructs the
Greeks validator with the new settings; missing providers reject and a missing
validator import fails startup or keeps reload latched. CANCEL and FORCE_FLAT
remain exempt. Before the change,
`tests/unit/test_roadmap_07_greeks_failure.py` failed all six original cases.
Each Greeks field is read once for validation and comparison; a test also
failed before this correction because a changing field was read twice. This
does not establish that different fields come from one atomic snapshot.
These checks do not establish universal fail-closed correctness. Greeks risk
remains disabled where its configuration is disabled.
The combined regression and existing risk suites completed with 318 passes:
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync pytest -q tests/unit/test_roadmap_07*.py tests/unit/test_greeks_limit_validator.py tests/unit/test_risk_engine_dlq.py tests/unit/test_risk_engine_dlq_storm.py tests/unit/test_risk_dlq_snapshot.py tests/unit/test_risk_engine_coverage.py tests/unit/test_risk_engine_coverage2.py --no-cov --tb=short`.

An experimental `pending_provider` can supply separate outstanding buy and sell
quantities to `PositionLimitValidator`. It fails closed on malformed or failed
snapshots and tests independent fill outcomes. This interface is not wired in
bootstrap: `ExposureStore` only records notional, not direction or quantity,
and the enforced path uses a separate shared ledger for terminal release. The caller
must make snapshot, decision and reservation atomic with position/fill updates;
otherwise concurrent approvals or a fill can undercount. AMEND must conservatively
include the old reservation until its outcome is confirmed. The existing default
legacy risk path still has the reported defect. The probe prints both the default
result and an external simulated reservation and exits nonzero while default
behavior remains unsafe. This is partial work, not a production fix.
The 2026-12-01 rerun,
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python scripts/roadmap/unit_07_pending_probe.py`,
reported `default_approvals=(True, True)` and simulated external reservation
`approvals=(True, False)` for a one-lot limit; it intentionally exits nonzero.
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync pytest -q
tests/unit/test_roadmap_07_pending_snapshot.py --no-cov` passed 13 tests,
including 108 safe starting states and candidate orders compared with an
independent enumeration of all fill quantities. This finite test does not
establish the 100% production metric or cover concurrent state transitions.
On 2026-12-13 the standalone `.venv/bin/python scripts/roadmap/unit_07_pending_probe.py`
still exited 1. Calling `RiskEngine.evaluate` twice in isolation grants both
orders. The boot-only pending ledger setting defaults to `enforce` since 2026-12-25.

With `HFT_PENDING_LEDGER=enforce`, the gateway-off bootstrap regression
`tests/unit/test_roadmap_07_default_assembly.py` now queues only the first
buy. Both paths reserve at the command boundary, after evaluation. The
[ledger lifecycle](../../modules/pending-exposure-ledger.md) accounts for
outstanding lots and fill/terminal order. `make harness-check` covers both
paths, a delayed terminal, changed authority during fsync, startup with a
missing owner, and a failed journal. Cross-boot recovery remains unproven.
The [durable admission measurement](ledger-journal-latency.md) includes the
adapter and disk wait. It cannot establish the risk-only latency target.

The real `PositionLimitValidator` now uses the same position reading for its
limit and cover decision; it rejects an over-limit order that crosses through
flat. The shared validator cover predicate and the engine's fast-gate and
post-approval cover checks also classify a cross-flat order as opening exposure.
The post-approval check treats `RuntimeError` and `KeyError` from an unavailable
position snapshot as not provably reducing. When StormGuard approves a
reduce-only exemption during HALT or STORM, `RiskEngine.evaluate` checks again
that the order does not cross flat. Regression cases in
`tests/unit/test_roadmap_07_position_snapshot.py` failed before each correction.
StormGuard's own predicate and gateway policy still use magnitude-only reduction;
the RiskEngine check protects its own evaluation path but this difference needs
cross-unit integration before claiming complete safety.
These fixes cannot resolve outstanding orders that fill between position reads.

Downward amendments retain their earlier reservation and age alone cannot release
unconfirmed orders. Lifecycle release, partial fills, restarts, reconciliation,
reservation bounds and worst-case position calculations remain unresolved.
The risk position lookup now includes strategy-attributed recovery entries and
fails closed for unattributed entries or a contended fill lock; CANCEL remains
available. The before-fix recovery regression produced 4 failures and 1 pass;
afterward the five cases pass. The recovery probe now reports
`recovered_position=1 max_lots=1 additional_buy=1 risk_approved=False` and exits 0.
`PositionStore.load_recovery` does not itself take the fill lock, so concurrent
recovery writes remain an integration concern. The position walk remains O(n):
a 1,000-sample diagnostic with 10,000 nonmatching positions measured P50
247,870 ns, P99 423,969 ns and P99.99 639,032 ns (not the million-sample
latency metric). Lock contention can reject legal orders. The gateway release
correction in the checkpointed history is a cross-unit edit and needs integration
review with unit 03. Do not deploy the exposure changes without lifecycle
reconciliation and review.

Malformed live-position identities, non-string recovered strategy identities,
and an invalid recovery map now fail closed. Before this correction, the
existing missing-symbol test and the new malformed-recovery tests failed because
risk approved the orders.
The unwired kernel now sends negative or future publication timestamps to the
slow path; they previously could be treated as fresh.
The latest two-worker `tests/unit/test_risk*.py` run had 487 passes with the
known timeout case deselected; the full run again timed out in
`test_risk_review_followups.py` while shutting down the execution router. The
timeout also reproduced in isolation with the pre-recovery-fix risk engine.
The 2026-12-01 two-worker rerun also had 487 passes and that one timeout, after
the comprehensive validator test fixture was corrected to return an integer
contract multiplier. Its 18 tests passed independently.
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache make check` passed lint,
typecheck, discipline and float-gate, then failed at dependency-boundary
because the default uv tool directory was read-only. Retrying that target with
`UV_TOOL_DIR=/tmp/uv-roadmap-tools` found import-linter absent from the offline
cache. `make hotpath-profile` in an earlier round stopped on an existing standard-logging keyword
argument error before reporting measurements.
The kernel's cached net position can lag fills and affects its approval; it must
not be wired to dispatch without current, complete position and pending exposure.

2026-12-06 order-path fixes (unwired kernel): rk rows are now a seqlock
(`RK_VER`; a row still mid-write after three snapshots is rejected with
`R_TORN_ROW`), the intent quantity reaches `risk_check_new` and `CMD_QTY`
(it was fixed at one lot), and a lost command row latches a sticky fault that
rejects NEW (`R_FAULTED`) until `control.reset_fault`. A rerun of
`uv run python -u scripts/roadmap/unit_07_kernel_check.py --samples 1000000 --cases 10000000`
reported 0 mismatches over 10,000,000 grid cases, P50 55.25 ns, P99 66.16 ns,
P99.99 7,523.77 ns (P99.99 missed the target in that run).

## Local shadow comparison

The current tree was also measured with one million calls:
`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python scripts/roadmap/unit_07_risk_shadow.py --samples 1000000`.
It reported zero mismatches and 125,028 slow codes; Python call P50/P99/P99.99
was 4,708/14,561/174,960 ns, and kernel-through-Python call latency was
557/1,623/28,975 ns. These are local diagnostic timings including Python and
timer overhead, not production or compiled-kernel acceptance measurements.

`UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-roadmap-cache uv run --no-sync python scripts/roadmap/unit_07_risk_shadow.py --samples 25200`
compared a 25,200-case Cartesian grid of prices, quantities, sides (including
invalid) and net positions from -7 to 7 on the real Python `RiskEngine` and
kernel with the same inputs: 0 decision mismatches among 22,038 kernel
decisions and 3,162 slow codes. Python call P50/P99/P99.99 was
4,512/20,092/218,129 ns; the kernel via Python call was 583/2,035/23,922 ns.
These call timings include Python
interface and timer overhead and are diagnostic only; they do not replace the
million-sample kernel benchmark or establish production parity. The fixture
has no pending orders and does not exercise the full production rule set.

## P5: former kernel slow codes decided in the kernel (2026-12-07, unwired)

`hotpath.risk.risk_decide_new` replaces `risk_check_new` in `kernel.emit_intents`; it returns
no slow code, so the R47 path emits no `OP_SLOW_INTENT`. `risk_check_new` is unchanged and still
used by the earlier shadow scripts. Mapping: unresolved row -> `R_UNRESOLVED`; halt-exempt ->
StormGuard's HALT/STORM rule ported (reducing first, then the exemption; HALT bypasses counted);
overflow -> `R_OVERFLOW` / `R_MULT_UNAVAILABLE`; daily loss -> `DailyLossLimitValidator.check`
ported over a seqlocked block that RiskPublisher publishes each cycle and on `on_pnl`, including
the next day's starting total, with kernel-requested latches applied by the publisher; stale
control -> `R_STALE_CONTROL` plus a counter logged as `hotpath_stale_control_rejects`;
reduce-only bypass -> `_reduces_with_pending` and StormGuard's reduce rule from the kernel net and
pending buys/sells passed in (0, 0 in `emit_intents` until the P3 ledger supplies them, which
matches today's assembly with no pending provider).

| Check | Command | Result |
|---|---|---|
| False rejects vs Python `RiskEngine.evaluate` | `UV_OFFLINE=1 uv run --no-sync python -u scripts/roadmap/kernel_slowcode_parity.py --cases 10000000 --stale-cases 10000 --workers 2` | 10,000,000 fresh-control cases (prod limits): 0 false rejects, 0 false approvals, 0 reason mismatches, 0 daily-loss mutation mismatches, 0 slow codes; PASS in 531 s |
| Stale control (reported, not gated) | same command | 10,000 cases: 1,813 rejected where Python approved, all `R_STALE_CONTROL` (fail closed by design) |
| Parity tests | `tests/unit/hotpath/test_hotpath_slowcode_parity.py` | randomized states with pending, edge table, halt-exempt rule, each former slow code, interpreted vs compiled |
| Decision latency (diagnostic) | scratch rdtsc loop, 1,000,000 calls, healthy state | `risk_decide_new` P50/P99 95/119 ns vs `risk_check_new` 85/118 ns; P99.99 8.1 us vs 1.1 us, one unisolated run |

Limits: the random population draws from the unit fuzz dimensions, not production traffic; the
SG daily-loss escalation and hold release that `evaluate` performs are left to the supervisor's
`_check_daily_loss_halt` tick.

### Config-reload state and halt-exemption revocation reach the kernel at once

Two Python states used to reach `risk_decide_new` late or not at all; both now arrive in the moment
they change (`tests/unit/hotpath/test_hotpath_config_and_exemption_sink.py`).

- Config reload: `RiskEngine.set_config_state_sink` (installed by `RiskPublisher`) sets
  `ctl[K_CONFIG_STATE]` (word 25) under the engine's config lock when a reload begins, the same
  moment `evaluate` starts rejecting every intent but CANCEL / FORCE_FLAT with
  `RISK_CONFIG_RELOAD_FAILED`. `risk_decide_new` rejects NEW with `R_CONFIG_RELOAD` (41, same
  reason text) while it is set. The word is cleared only by a publish cycle that started after the
  reload finished, completed without raising, and saw no newer reload (generation check under the same
  lock), so the kernel never decides from rows published before the reloaded config: it rejects up to
  one cycle longer than `evaluate` does, never shorter. A reload that lands mid-`evaluate`
  (`RISK_CONFIG_CHANGED`) leaves the word set the same way.
- Halt exemption: `StormGuard.set_halt_exempt_sink` (installed by `RiskPublisher`) clears
  `ctl[K_HALT_EXEMPT]` before `revoke_halt_exemption` returns, under StormGuard's lock, and the
  per-cycle mirror of the word runs under that lock too, so a cycle that read the set before a revoke
  cannot write the stale 1 back. The next `risk_decide_new` after the revoke sees it.
- Fail closed: a sink that raises never aborts the revocation. StormGuard logs
  `halt_exempt_sink_failed` and calls the failure sink, which sets `ctl[K_EXEMPT_SYNC_FAULT]`
  (word 26); `risk_decide_new` then rejects every NEW with `R_EXEMPT_SYNC` (42,
  `HOTPATH_HALT_EXEMPT_SYNC_FAILED`) until a publish cycle rewrites `K_HALT_EXEMPT` from the
  exemption set and clears the word. A config sink that raises is logged and never aborts the reload;
  the next cycle's snapshot sets the word again if the engine is still in a failed reload.

Remaining limits: only one sink per StormGuard and per RiskEngine (a second publisher replaces the
first); a grant still reaches the kernel on the next publish cycle (late in the fail-closed direction);
`risk_check_new` (the pre-P5 decision, used by the shadow scripts) does not read the two new words.

## Local kernel reruns on 2026-12-14

Each unpinned run used one million timed decisions and the
full billion-case grid. All three exited 1. Each grid had 314,359 approvals,
999,685,641 rejections and no mismatches. Concurrent local work shared the
host, so these results cannot isolate a code regression.

| Run | P50 ns | P99 ns | P99.99 ns | Decisions/s | Grid seconds |
|---|---:|---:|---:|---:|---:|
| 1 | 76.34 | 91.74 | 11,152.42 | 4,173,487 | 112.797 |
| 2 | 76.34 | 88.39 | 11,276.95 | 3,367,125 | 135.098 |
| 3 | 92.41 | 99.78 | 20,925.68 | 3,799,742 | 152.317 |

After these runs the probe was tightened to require the unrounded
10,000,000 decisions/s floor in addition to the three latency ceilings,
checksum and grid parity. The timed loop and oracle are unchanged.

## CPU-affinity reruns on 2026-12-14

With local CI stopped, the same workload ran three times on the first
available CPU using the exact table command in the project virtual
environment. All three runs exited 0 with a zero checksum and zero oracle
mismatches. Each run timed one million decisions including sample writes
and compared 1,000,000,000 grid cases. No samples were discarded.
CPU affinity does not reserve the processor or provide a scheduling guarantee.

| Run | P50 ns | P99 ns | P99.99 ns | Decisions/s | Grid seconds |
|---|---:|---:|---:|---:|---:|
| 1 | 55.25 | 78.44 | 2,543.37 | 14,181,032 | 35.740 |
| 2 | 55.25 | 57.97 | 2,562.47 | 14,433,409 | 39.130 |
| 3 | 64.80 | 82.53 | 1,381.84 | 12,113,076 | 39.989 |

The recorded local passes apply only to this workload and CPU placement.
The earlier concurrent runs missed both throughput and P99.99. These
observations cannot isolate the cause of the difference or establish
production service performance.

## Closing orders share the account's lots (2026-12-25)

`HFT_PENDING_LEDGER` now defaults to `enforce`. During HALT or reduce-only, a close may use at
most the smaller of what the strategy and what the account still hold after the closes already
working. The counter-example (strategy A +2, B -1, account +1, A sends two sells) is refused at the
second sell. `tests/unit/test_halt_close_account_limit.py` covers it with partial fills, unconfirmed
cancels, timeouts, reconnects, FORCE_FLAT and 250 random order histories.

The production status of the rows above stays as it is: the compiled hotpath kernel does not have
this limit, and nothing was measured against a broker. The journal of an earlier boot is not
replayed; a restart relies on boot recovery cancelling working orders first.

## The compiled kernel stops on a position conflict and shares the account's lots (2026-12-25)

This closes the gap named in the section above, in code and local tests only. No status changes.

- Conflict: StormGuard writes `ctl[K_POSITION_CONFLICT]` under its own lock when the platform's and the
  broker's positions disagree. Every NEW is then refused (43, `POSITION_CONFLICT`), in every state and
  with a halt exemption too. If that write fails, NEW is refused (44) until the next good publish cycle.
  The kernel looks again before it publishes a row, and the consumer and the dispatcher look again after.
- Closing limit: under HALT (45) or platform reduce-only (46) a close must fit the smaller of the
  strategy's and the account's room, net of working closes. The event loop computes the room and
  `RiskPublisher` publishes it. A missing or old room is 0. The kernel sends no second close until the
  published room counts the first one.
- Python already refused all of this before the broker call on the path that is wired. The dispatcher
  still drops every kernel NEW during HALT. The unwired `PreparedKernelSend` registration checked
  neither rule and now checks both.

Tests: `tests/unit/hotpath/test_hotpath_closing_limits.py`, including A +2 / B -1 / account +1 and 120
random histories against StormGuard, OrderAdapter and SharedAdmission with a fake broker call.

Latency on a shared WSL2 host, pinned to one CPU, 1,000,000 samples per run, three processes per side:

| Decision | P50 before | P50 after | P99 before | P99 after |
|---|---:|---:|---:|---:|
| `risk_check_new` (`unit_07_kernel_check.py`, 20,000,000 grid cases) | 56.5-56.8 ns | 56.5-58.2 ns | 59-61 ns | 60-72 ns |
| `risk_decide_new` (same timing loop, normal state) | 121-138 ns | 134-155 ns | 126-235 ns | 143-208 ns |

`risk_check_new` is unchanged code, so its row shows the noise of the host. Two of its three runs after the
change missed the 5,000 ns P99.99 ceiling (12,025 and 8,541 ns) and exited 1. `risk_decide_new`, the
production decision, is about 14 ns slower at P50, almost all of it from the HALT / reduce-only test.

Limits: reduce-only reaches the kernel on the next publish cycle (10 ms); until then only the Python
path refuses. Nothing was measured against a broker or in production.
