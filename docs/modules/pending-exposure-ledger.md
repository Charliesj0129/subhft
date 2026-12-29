# Pending exposure ledger core

`src/hft_platform/risk/pending_exposure.py` is the synchronous, single-owner
ledger behind `SharedAdmission` when `HFT_PENDING_LEDGER=enforce`. This is
the default; `off` disables it. The Python order path uses reservations, external position observations
and cumulative fills. The standalone core supports additional operations below.
See `tests/unit/test_pending_exposure.py` for core behavior and
`tests/unit/test_admission_release_adapter.py` for the adapter boundary.

## Identity and ownership

`admit((account, strategy, symbol, side), qty, account_limit, strategy_limit)`
returns a journal record containing `order_id`. The owner constructs the key
`(account, strategy, symbol, side, record["order_id"])`. Each successful admission
issues the next positive signed 63-bit integer. Capacity and position rejections
do not issue an identity. Exhaustion freezes globally; identities never wrap or
reuse reclaimed slots. Persist the admission before exposing its identity to any
external consumer. Recovery must use the complete durable prefix, never an older
checkpoint without its journal tail.

All mutations run on one owner without an intervening `await`. The core hands
immutable checkpoint inputs to a caller-owned worker process; it has no
persistence implementation. The caller must persist every
returned record, including `ExposureError.record`, before the next event or
external action. Persistence failure stops external actions. A `None` result is
a duplicate/no-op, never dispatch permission. Initial account and strategy
positions must come from complete, trusted reconciliation; zero is not an
acceptable substitute for missing evidence.

```text
admit -> reserved --mark_sent--> send_uncertain --ack--> working
            |                                      |
       reject_unsent                       terminal(cumulative=None)
            |                                      |
            v                                      v
         terminal                          terminal_unresolved
            ^                                      |
            +--------- terminal(trusted cumulative) +

observe_deal: W -> U
begin_apply -> durable record -> external PositionStore
  -> finish_apply: U -> position
  -> fail_apply: proven not applied; keep U for retry
  -> mark_unknown: frozen until resolve(incident_id, applied)
```

Quantities, sums and positions are exact integers, with a signed 63-bit bound.
The core has no price or timestamp fields. A later integration must retain
scaled-int x10000 prices and exchange/source timestamps alongside
`timebase.now_ns()`; it must not infer timestamps from this journal's sequence.

## Capacity and reclamation

Order, exposure bucket, active alias, deal and incident capacities default to
10,000 independently. Account/strategy position maps also use `bucket_capacity`;
position entries are never reclaimed because their initialization is evidence.
The reclaimed alias window defaults to 100,000 identities.

Eligible orders have `state == "terminal"`, `W == U == 0`, `C == A`, and no
unresolved attributed deal or alias orphan. The radix index selects the lowest
eligible issued order id regardless of completion order. Its eight fixed levels
give O(1) selection in the bounded 63-bit domain, with no scan of live orders.
Removing an order also removes its owned deal and alias records and decrements
bucket owner counts; zero-owner exposure buckets disappear. Applied positions
remain. No TTL releases exposure.

Each capacity-requiring call has `RECLAIM_BUDGET = 32` cleanup units. Removing
one terminal order costs one unit plus one per owned deal or alias. The next
oldest eligible order is inspected before deletion; insufficient budget refuses
promptly and journals any completed evictions. This also bounds alias, deal and
orphan admission cleanup. An order with more metadata than the entire budget
cannot be reclaimed by an owner-loop call; capacity failure requires explicit
reconciliation rather than an unbounded cleanup or reordering oldest-first
reclamation. Terminal reports and cancels do not require cleanup capacity and
remain available while admissions are frozen.

Immutable checkpoint rows are maintained in insertion-ordered chunks of at most
64 entries, rebuilt on mutation. Captures copy chunk references; they never scan
all orders, serialize JSON or hash the checkpoint on the owner loop. Read-only
revalidation and duplicates do not accumulate deferred freezing work. The core
still allocates Python records and containers; these latency tests do not grant
production hot-path wiring approval.

Aliases are `(trade_date, broker_alias)` identities; callers must establish their
uniqueness across the ledger's broker/account universe for that date. Reclaimed
aliases enter a bounded FIFO in eviction order. A late dated alias inside that
window, or any reclaimed issued order id, increments `duplicate_count` without
changing exposure. The duplicate counter is observational and is intentionally
not journaled or checkpointed. Outside the FIFO, an unknown alias creates an
incident and freezes admissions until exact explicit reconciliation. Binding
that alias later validates its known account/symbol and pins the owning order
until `resolve_alias_report`; binding alone does not resolve its evidence.

## Checkpoint and replay

On a running event loop, `snapshot()` returns an immutable `LedgerCapture`.
Pass it to an isolated worker process and call `serialize()` there to produce
the unchanged version-2 JSON-compatible checkpoint and SHA-256 checksum. Calling `serialize()`
on an event loop or on another thread in the owner process raises
`ExposureError`. Loop captures retain their originating process id and refuse
serialization anywhere in that process, even after the loop stops. Outside an
event loop, `snapshot()` retains the synchronous detached dict API. `capture()` always returns an immutable
handoff, independent of context. All capture containers and values are immutable;
no mutable ledger object reaches the worker. A separate process isolates both
JSON encoding and Python GC pauses; chunked work in a thread cannot isolate GC.
The caller owns process startup and transport; prestart the worker outside the
hot path. Feed `capture.packets()` incrementally, at most `HANDOFF_CHUNK = 128`
immutable tokens per owner call, including nested aliases/deals. Assemble them
with `LedgerCapture.from_packets()` in the worker. Persist the checkpoint there
and return only a small sequence/checksum receipt: transporting an entire capture
or checkpoint through a process executor would let its pickle/unpickle hold the
owner interpreter lock for milliseconds. This core starts no process and performs
no IPC on the owner loop.

```text
owner loop                            worker process
PendingExposureLedger.snapshot()
  -> LedgerCapture.packets() -------> LedgerCapture.from_packets()
  -> continue mutations                 -> serialize() -> persist
  <--------------------------------- small sequence/checksum receipt
```

Store the checkpoint atomically at the durable sequence boundary together with
consistent external positions and source-event state. The checksum detects
accidental corruption, not authenticity; only trusted checkpoint data is valid
input. Restoration detaches all mutable data from the input as well.

`replay(records, snapshot=...)` restores the issuance watermark, ownership,
eligibility, dated alias FIFO, positions, deals, incidents and sequence. It
requires the same capacities and exact deterministic journal transitions. Cold
replay does not apply the owner cleanup budget to successful operations, so older
successful journals remain valid after a cleanup-budget change; rejected
operations replay their explicit eviction list. The checkpoint schema, canonical checksum and insertion ordering
are unchanged. Fault
records retain any evictions performed before the failed operation so replay
reproduces both cleanup and freezing. Only an incomplete final record is ignored;
an internal gap is rejected. Any unfinished `begin_apply` becomes unknown and
cannot be automatically applied again. Every restart re-arms the recovery gate;
`complete_recovery()` is an external reconciliation assertion, not proof that a
broker snapshot was complete. A saturated global fault has no automatic rearm.

## Safety checks

All test names below are in `tests/unit/test_pending_exposure.py`.

| Safety property | Asserting test(s) |
|---|---|
| Issued ids survive checkpoints/restarts and never wrap | `test_issued_ids_increase_across_checkpoint_replay_and_restarts`, `test_order_id_exhaustion_freezes_without_reusing_last_identity` |
| Opposite working sides do not net; revalidation excludes self once | `test_admission_uses_separate_working_directions_and_own_revalidation` |
| Strategy limits span accounts | `test_strategy_limit_spans_accounts` |
| Reduce-only cannot cross flat or rely on an uncertain apply | `test_reduce_only_unwinds_over_limit_without_crossing_flat`, `test_uncertain_apply_forbids_cross_account_reduce_only_until_resolved` |
| Terminal before deal retains confirmed, unbooked fills | `test_terminal_before_deal_counts_evidence_only_once`, `test_terminal_without_cumulative_retains_exposure` |
| Sent uncertainty cannot be released as unsent | `test_sent_uncertainty_forbids_unsent_rejection` |
| Fill retry books each deal once, with exact incident ownership | `test_known_not_applied_can_retry_without_double_booking`, `test_uncertain_incidents_require_exact_tokens`, `test_parallel_apply_incidents_stay_frozen_until_both_outcomes_known` |
| Orphans freeze and cannot be cleared as generic faults | `test_orphan_requires_matching_deal_and_rejects_duplicates`, `test_unknown_order_deal_cannot_clear_freeze_as_generic_fault` |
| Unresolved alias evidence pins the owning order | `test_bound_alias_orphan_prevents_reclamation_until_exact_resolution`, `test_alias_binding_rejects_conflicting_orphan_attribution` |
| Capacity never evicts live or unresolved exposure | `test_order_capacity_fails_closed_when_reservations_are_live`, `test_reclamation_preserves_orders_with_unresolved_exposure`, `test_deal_capacity_does_not_evict_active_identity` |
| All four reclaimable capacities reproduce success and failure cleanup | `test_capacity_reclaims_owned_metadata_and_replays_every_checkpoint`, `test_capacity_fault_replays_evictions_before_rejection` |
| Oldest eligible selection survives out-of-order terminal events and radix boundaries | `test_seeded_reclamation_matches_oldest_eligible_reference`, `test_reclamation_selects_oldest_across_radix_boundaries` |
| Reclaimed ids and dated aliases cannot book late fills again | `test_reclaimed_reports_and_deals_do_not_change_exposure`, `test_reclaimed_alias_window_is_dated_bounded_and_replayed` |
| Checkpoints are detached in both directions; tail equals complete replay | `test_checkpoint_restore_does_not_share_aggregate_lists`, `test_checkpoint_restore_does_not_share_order_deal_lists`, `test_checkpoint_tail_matches_complete_replay` |
| Corruption, missing journal records and tampered issued ids fail closed | `test_checkpoint_corruption_and_capacity_mismatch_are_rejected`, `test_journal_sequence_corruption_and_nonfinal_torn_records_rejected`, `test_replay_rejects_tampered_issued_order_id` |
| Malformed quantities and identities cannot enter accounting | `test_terminal_duplicate_validates_integer_cumulative`, `test_amend_confirmation_requires_integer_quantity`, `test_deal_identity_requires_string_and_freezes_scope`, `test_admission_overflow_preserves_exposure_and_freezes` |

## Reproducible throughput measurement

```sh
.venv/bin/python tests/benchmark/micro_bench_pending_exposure.py \
  --orders 50000 --capacity 10000 --repeats 3
```

The harness fills capacity before timing, keeps normal GC enabled and returns
JSON with each sample and median. `reserve` measures admission plus terminal;
`cancel` adds send and alias acknowledgment; `fill` also observes a deal, begins
and finishes position application. Fill sides alternate to keep positions
bounded. The harness checks retained order capacity and zero working/unbooked
exposure. Durable IO, source acknowledgment, actual PositionStore workers,
queues, broker RTT and kernel mirrors are excluded. Shared-host throughput is
indicative, not an SLA or a substitute for the later integration simulator.

Sample on 2026-12-04, CPython 3.12.12, using the command above on this shared
sandbox without CPU pinning:

| Lifecycle | Median orders/s across three samples |
|---|---:|
| `reserve` | 56,453 |
| `cancel` | 33,069 |
| `fill` | 20,260 |

The separate bucket-pressure sample evicted 10,000 eligible orders before a
capacity rejection in 24,911,031 ns (24.91 ms). Both live bucket owners remained.
This demonstrates why average throughput cannot establish the event-loop
latency budget for wiring this core.


## Worst-case owner-call checks

The 1 ms owner-call budget is measured by the benchmark; the unit suite asserts only
structure. Wall-clock assertions failed intermittently under host load and coverage
tracing, so no unit test reads a clock.

```sh
uv run pytest -p no:cacheprovider -q tests/unit/test_pending_exposure_latency.py
.venv/bin/python tests/benchmark/micro_bench_pending_exposure.py --section latency --repeats 3
```

`tests/unit/test_pending_exposure_latency.py` runs with coverage on and asserts bounded
work and behavior: the cleanup budget of each capacity refusal and its journaled
eviction list, frozen cancels, a single terminal owning 10,000 aliases or deals,
checkpoint and replay equality, and captures after 10,000 revalidations or duplicates
(no deferred freezing work). Every handed-off packet holds at most `HANDOFF_CHUNK`
immutable tokens, and releasing a replaced capture takes at least
`10,000 // RELEASE_CHUNK` owner-loop callbacks instead of one. The worker test checks
every value for immutability, observes JSON encoding only in another process while
the owner mutates, and compares the complete checkpoint including checksum with the
original version-2 encoding. The nested-alias case also runs GC in that process while
the owner revalidates, and stored artifacts are checked against the complete original
checkpoint. Churn checks insertion ordering, bounded chunk retention and every saved
replay tail.

`tests/benchmark/micro_bench_pending_exposure.py --section latency` is not collected by
the unit suite. For each scenario above it times every owner call with
`timebase.now_ns()` and prints one line per scenario to stderr (slowest and median call,
call count, `BUDGET_NS` of 1,000,000 ns), then adds the same numbers to the JSON as
`owner_call_latency`, including `within_budget` per scenario and `all_within_budget`.
Scenarios cover the four capacity refusals with their frozen cancels, a terminal and an
admission over 10,000 aliases or deals, a successful budget-limited admission, packet
extraction and release callbacks for an exhausted, closed and unstarted capture,
snapshots of 10,000 orders, snapshots after revalidations and duplicates, process handoff,
and revalidation while the worker serializes and runs GC. The command exits 0 even when
a scenario is over budget; add `--enforce-budget` to exit 1 instead. Shared-host numbers
are indicative: a single outlier call is possible, so judge a budget breach by repeating
the run, not by one sample.

Sample on 2026-12-06, CPython 3.12.12, three repeats on this shared sandbox without CPU
pinning, slowest call per scenario family:

| Scenario family | Slowest call (ns) | Median (ns) |
|---|---:|---:|
| capacity refusal (bucket, alias, deal, orphan) | 234,007 | 153,606 to 181,783 |
| frozen cancel after a refusal | 18,010 | 12,367 to 13,528 |
| terminal or admission over 10,000 aliases or deals | 79,918 | 24,157 to 64,127 |
| successful budget-limited admission | 142,717 | 138,528 |
| snapshot (all maps, after revalidations or duplicates, nested aliases) | 40,898 | 8,761 to 38,317 |
| packet extraction, exhausted capture | 220,168 | 14,550 |
| release callback | 281,508 | 13,603 to 16,746 |
| packet extraction during process handoff (plain and nested) | 535,790 | 20,764 to 22,942 |
| revalidation during worker serialization and GC | 224,417 | 4,262 |

All scenarios were within 1,000,000 ns in that run. Single calls reach 1 to 3 ms while
another four-worker pytest run shares the host, with medians unchanged near 15,000 ns:
four consecutive one-repeat runs under that contention each reported two or three
scenarios over budget, and three diagnostic runs with `gc.callbacks` found no garbage
collection overlapping any over-budget call. Run the harness on an idle host before
judging a breach, and repeat it.


## Durable journal

For enabled order services with pending admission enforced, bootstrap binds
`risk/admission_journal.py` to the shared owner. Each process opens an exclusive
0600 file at `.state/pending-ledger-<uuid>.journal`. The account slot is stored
as `single`. The engine checks owner identity across risk, gateway when present,
order and execution. Missing ownership or startup failure prevents startup of
order services. Cancellation during startup waits for the file-opening worker
and closes any unclaimed writer, even under repeated cancellation. See
`tests/unit/test_admission_journal.py`.

A NEW reserves before queueing. The adapter consumes that reservation once
and awaits durable `mark_sent` with a one-second deadline. It then checks
the latest trading conditions before one broker attempt. If it can prove that
the call never started, it records `abort_uncalled`. A possible broker attempt
keeps the reservation until fill or terminal evidence arrives. Journal failure
blocks further NEW orders and leaves cancellation available. Fills update the
PositionStore before the router reports applied quantity to admission.

The service drains the journal after stopping producers. This is a per-boot
audit stream. There is no automatic cross-boot recovery from these files.
Restart still requires broker reconciliation. Terminal records can be queued
when a process crashes. No atomic PositionStore checkpoint is provided here.

`risk/ledger_journal.py` provides the underlying group commit implementation.

- The owner loop calls `append(record)` (no IO; stores a reference in a
  preallocated power-of-two ring and sets a `threading.Event`), then
  `await wait_durable(seq)` before the external action the record guards
  (in the service this is dispatch after `mark_sent`). All waiters
  of one batch share one future; a cancelled waiter does not cancel the others.
- The writer drains pending records, encodes with msgspec and completes short
  writes. Zero progress fails the journal. The default `durability="fsync"`
  uses one `fdatasync` per batch. The standalone option
  `durability="write"` survives a process crash but not an OS crash. It then
  publishes the durable sequence via `call_soon_threadsafe`.
- Fail-closed and sticky: a full ring, an out-of-sequence append, an encode
  error, or a write/fsync `OSError` moves the journal to `failed`. Appends and
  waits then raise `JournalFailedError`; `ledger_journal_failed` is logged and
  `circuit_breaker_state{component="ledger_journal"}` is set to 1. There is no
  dedicated metric yet: adding one needs `observability/metrics.py`, outside
  this packet.
- Frame: 24-byte header (magic, length, seq, payload CRC32, header CRC32) plus
  JSON payload. `read_journal` accepts an invalid region only if no valid
  header follows it (torn tail, including a zero-filled tail); a corrupt frame
  before a valid one, a gap, or a reordered sequence raises
  `JournalCorruptError`. Opening a journal truncates a torn tail.
  `replay_ledger(path, snapshot=...)` feeds the records after the checkpoint
  sequence to `PendingExposureLedger.replay`.
- `close()` drains, joins the writer and closes the file; it blocks and is for
  shutdown only.

TODO, not implemented: rotation and size bound. The file grows without limit.
The intended hand-off is to write a checkpoint atomically at sequence S (with
the PositionStore and source-event checkpoints), then start a new journal file
whose first record is S+1, and delete the old file only after the checkpoint
is durable. `replay_ledger` already skips records at or below the checkpoint
sequence.

Latency: [docs/roadmap/p0/ledger-journal-latency.md](../roadmap/p0/ledger-journal-latency.md).
On this WSL2 host the owner's <= 15% order-path budget was not met at either
durability level.

| Behavior | Test (`tests/unit/test_ledger_journal.py`) |
|---|---|
| Crash at every byte offset replays to the last complete record | `test_replay_after_crash_at_every_offset_equals_last_durable_record` |
| Torn tail accepted only at the end; truncated on open | `test_read_accepts_corrupt_final_record_as_torn_tail`, `test_read_accepts_zero_filled_tail_as_torn`, `test_open_truncates_torn_tail_and_continues_sequence` |
| Corrupt middle, gap and reorder rejected | `test_read_rejects_corrupt_middle_record_payload`, `test_read_rejects_corrupt_middle_record_header`, `test_read_rejects_sequence_gap_and_out_of_order` |
| fsync/write error, ring full, out-of-sequence -> failed state | `test_fsync_error_enters_failed_state_and_refuses_appends`, `test_write_error_enters_failed_state_at_write_level`, `test_ring_full_enters_failed_state_without_dropping`, `test_append_out_of_sequence_enters_failed_state`, `test_failure_sets_circuit_breaker_metric` |
| Durable-seq waits resolve in order; cancellation is isolated | `test_wait_durable_resolves_in_sequence_order`, `test_wait_durable_cancel_does_not_cancel_other_waiters` |
| Writer stops cleanly after draining | `test_writer_thread_stops_cleanly_after_draining` |


## Kernel ledger (`hotpath/ledger.py`, not wired)

`src/hft_platform/hotpath/ledger.py` is a numba port of the admission and
fill-application path of this core, for P7 to call from the kernel. Nothing
calls it yet: not `hotpath/kernel.py`, `hotpath/risk.py` or any service.

All state lives in one preallocated int64 arena from `new_ledger(n_strategies,
n_symbols, order_capacity, bucket_capacity, deal_capacity, incident_capacity)`.
That call is the only allocation. Every `ledger_*` function is
`njit(cache=True, nogil=True)`, takes the arena plus int64 arguments and
returns an int64 code. One thread owns the arena, just as one event loop owns
`PendingExposureLedger`.

| Kernel function | Python method | Notes |
|---|---|---|
| `ledger_set_strategy_position(lg, st, sy, qty)` | `set_strategy_position` | |
| `ledger_set_position(lg, st, sy, qty)` | `set_position` | the one account |
| `ledger_admit(lg, st, sy, side, qty, account_limit, strategy_limit, reduce_only)` | `admit` | the issued id is in `lg[H_LAST_ID]` |
| `ledger_mark_sent(lg, st, sy, side, oid)` | `mark_sent` | |
| `ledger_ack(lg, st, sy, side, oid, has_cum, cum)` | `ack` without alias | `has_cum=0` means `None` |
| `ledger_terminal(lg, st, sy, side, oid, has_cum, cum)` | `terminal` | |
| `ledger_reject_unsent(lg, st, sy, side, oid)` | `reject_unsent` | |
| `ledger_observe_deal(lg, st, sy, side, oid, deal_id, qty)` | `observe_deal` | deal ids are positive int64 |
| `ledger_begin_apply(lg, st, sy, side, oid, deal_id)` | `begin_apply` | after `L_OK`, the incident id is `lg[H_SEQ]` |
| `ledger_finish_apply` / `ledger_fail_apply(lg, st, sy, side, oid, deal_id, incident_id)` | `finish_apply` / `fail_apply` | |
| `ledger_orphan(lg, has_account, sym, deal_id, qty)` | `orphan` | `sym=-1` means `None` |

Read helpers are `ledger_frozen`, `ledger_order_row`, `ledger_deal_row` and
`ledger_first_eligible`. `export_state` gives a Python view of the arena for
tests and diagnostics; it allocates, so keep it off the hot path.

Return codes:

- `L_OK`: Python returned a record and `H_SEQ` advanced.
- `L_NOOP`: Python returned `None`.
- `L_REJ_*`: Python raised `ExposureLimitError` with no record; nothing changed.
- `L_ERR_*`: Python raised `ExposureError` with no record.
- `F_*` (from `L_FAULT_FIRST` up): Python journals an incident and raises; the kernel applies the same freeze.

`FAULT_TEXT` and `REJECT_TEXT` hold the exact Python messages.
`CAPACITY_CODES` lists the faults that Python raises as
`ExposureLimitError`.

Layout:

- header
- buckets `[NS, NY, 2]`: W, U, owner count
- positions `[NS, NY]`: account and strategy values, their initialised flags, pending applies
- per-symbol freeze counts
- order pool and deal pool, each with a free stack
- orphan pool
- open-addressing indexes: linear probing, backward-shift deletion, table size the
  smallest power of two at or above twice the capacity
- min-heap of reclaimable order ids

An index's home slot is a multiplicative hash of the id, masked to the table
size. The first version used plain `order_id & mask`. Sequential ids then
form one occupied run as long as the capacity, and every eviction scanned the
whole run: admit plus mark_sent took about 1.8 us P50 inside njit. Hashing the
id brought that down to the figures in the latency table below.

Capacity never evicts a live order. Reclamation takes only terminal orders with
W == U == 0, C == A and no unresolved orphan deal, lowest id first, within the
same `RECLAIM_BUDGET` of 32 units. When nothing can be reclaimed, the
admission faults with `order or bucket capacity` and that symbol freezes,
exactly as in the Python core.

Where the kernel differs from the Python core (each difference leaves the
kernel narrower or more closed, never more open):

- One account. The account and strategy buckets are the same array; both
  position maps are kept and checked.
- Strategy, symbol and side are dense indices. An index outside the arena is an
  `invalid order identity` or `invalid order scope` fault. An orphan for a
  symbol outside the universe is a global `invalid orphan` fault.
- Order ids stop at `MAX_QTY - 1`, because `next_order_id` must fit in int64.
- Not ported: broker aliases, amend, revalidate, `mark_unknown` and
  `resolve`, orphan and fault resolution, recovery, replay and checkpoints.
  Without them, the kernel cannot clear a freeze.
- `pending_applies` is kept and checked. With one account, though, an open
  apply already freezes its symbol, so the reduce-only override it guards can
  never be reached. For the same reason, a mutation that removes the check
  survives the tests.

Evidence:

- Differential run: `scripts/roadmap/kernel_ledger_diff.py diff --sequences
  1000000 --workers 4 --seed 1` compares the decision and the complete state
  after every operation. The final code ran 1,000,000 sequences
  (43,910,715 operations, seeds 1..1e6, 684 s) with zero mismatches.
  `tests/unit/hotpath/test_hotpath_ledger.py` runs the same harness on about
  1e4 operations, plus directed cases: capacity full, reclaim order, reclaim
  budget, reduce-only at flat, terminal before deals, duplicate and conflicting
  deals, partial fills, overflow at `MAX_QTY`, orphans, incident exhaustion.
- `NUMBA_DISABLE_JIT` parity: an interpreted copy of the module returns the
  same codes and leaves a bit-identical arena after every operation.
- No allocation: the freshly compiled LLVM IR of every ledger function contains
  no `NRT_MemInfo_alloc` or `NRT_Allocate`. The same test shows that a
  function that does allocate is detected.
- Latency: `scripts/roadmap/kernel_ledger_diff.py bench --n 200000`, order
  capacity 1024, every admission reclaims one terminal order. Three runs on
  this WSL2 host, with no CPU isolation and other agents running:

| admit + mark_sent | P50 | P99 | P99.9 |
|---|---|---|---|
| inside njit (TSC) | 163-178 ns | 291-295 ns | 394-1531 ns |
| from Python (two dispatcher calls, perf_counter_ns) | 973-1285 ns | 2762-3150 ns | 16-31 us |

## Hot-path journal (`hotpath/journal.py`, not wired)

The in-window journal for the compiled order path (packet P4). Record layout and
op codes follow the shared record spec: eight int64 words per record (seq, op,
order_id, packed strategy/symbol/side, qty, price x10000, ts_ns, commit word
`seq ^ 0x5A5A5A5A5A5A5A5A`). `risk/ledger_journal.py` stays as the
thread-based reference; this module reuses its `JournalError` and
`JournalCorruptError` and its torn-tail rule.

- `journal_append` (numba, `nogil`, single producer): refuse if `J_FULL` is
  set; claim slot `(seq - 1) & mask`; store the commit word 0, release fence,
  write w0..w6, release-store the commit word, advance `J_NEXT`. Returns the
  sequence, or 0 when refused. No allocation, no IO. Measured 64-81 ns P50.
- Ring: `HotpathJournal` creates the ring file with `O_EXCL` (an existing ring
  is a crashed epoch's recovery input), maps it `MAP_SHARED` and mlocks it.
  mlock failure: `mlock_policy="refuse"` raises `JournalMlockError`;
  `"warn"` logs `hotpath_journal_mlock_failed` and continues, with the risk
  that ring pages are swapped out and an append takes a major page fault in the
  admission window. Default: `HFT_JOURNAL_MLOCK` if set, else `refuse` when
  `HFT_ORDER_MODE=live`, else `warn`.
- Full ring: a slot is reused only after the drainer has fsynced the record it
  held (`J_RELEASED`). With no free slot the append sets `J_FULL` and refuses;
  the flag is sticky (every later append is refused) until the drainer has
  drained the ring to half capacity and clears it. The kernel reads it with
  `journal_full(ctl)` and reports `R_JOURNAL_FULL` (value 40, `R_JOURNAL_FULL` in
  `hotpath/risk.py`; the kernel reports the same constant). Metrics:
  `circuit_breaker_state{component="hotpath_journal"}` is 1 for each full
  episode and `risk_reject_total{reason="R_JOURNAL_FULL",strategy="hotpath"}`
  counts refusals; both children are created at 0.
- Drainer thread: copies the committed run in sequence order to
  `journal-e<epoch>-s<first_seq>.seg` files (64-byte header, then raw records),
  one `fdatasync` per batch, rotation every `segment_records` records (the new
  segment's header and directory entry are synced first). An `OSError` stops
  the drainer, sets the breaker gauge to 1 and leaves the records in the ring.
  `sync_stats()` reports batch P50/P99/max.
- Recovery: `recover(ring_path, segment_dir)` reads the segments, then the ring
  (process crash) and returns contiguous records `1..last_seq`. Without the ring
  (OS crash) it returns the fsynced prefix and `gap` = sequences known to be
  missing (from `expected_last_seq` or stranded ring records), for broker
  reconciliation to close. An uncommitted record is accepted only as the final
  record of the last segment or the ring slot of the next sequence; any other
  invalid record, a sequence gap, a record in the wrong ring slot, or a ring
  record that differs from its disk copy raises `JournalCorruptError`. The
  commit word guards the sequence only; there is no payload checksum.
- Replay: `ledger_records` / `replay_pending_ledger` map SEED_POSITION
  (`set_strategy_position` + `set_position`), ADMIT, MARK_SENT, REJECT_UNSENT,
  ACK and TERMINAL (w4 = cumulative, -1 = none) onto
  `PendingExposureLedger.replay` for one account. ADMIT is replayed with
  unlimited limits (the kernel already decided). EPOCH_START and CHECKPOINT are
  skipped; the deal, orphan, freeze and abort ops need identifiers the 64-byte
  record does not carry and raise `JournalReplayError`.

Evidence: [docs/roadmap/p0/ledger-journal-latency.md](../roadmap/p0/ledger-journal-latency.md)
(P4 section; 10,000-SIGKILL run and append micro-bench).

| Behavior | Test (`tests/unit/hotpath/test_hotpath_journal.py`) |
|---|---|
| Record layout, commit word | `test_append_writes_spec_layout_and_commit_word_last` |
| Ring full: sticky refusal, cleared by the drainer, metrics | `test_append_refuses_when_ring_full_and_refusal_is_sticky`, `test_drainer_clears_full_at_half_capacity_and_reports_metrics` |
| Rotation, batched fdatasync, fdatasync error | `test_drainer_rotates_segments_with_one_fdatasync_per_batch`, `test_drainer_fdatasync_error_keeps_records_in_ring_and_trips_breaker` |
| Process crash / OS crash recovery and gap | `test_recover_process_crash_takes_undrained_records_from_ring`, `test_recover_os_crash_truncated_segment_returns_synced_prefix_and_gap` |
| Torn tail only at the end; gaps and corruption rejected | `test_read_segments_*`, `test_read_ring_*`, `test_recover_rejects_ring_and_disk_disagreement` |
| mlock policy | `test_mlock_failure_refuses_under_refuse_policy`, `test_mlock_failure_warns_and_continues_under_warn_policy`, `test_default_mlock_policy_refuses_in_live_and_warns_otherwise` |
| NUMBA_DISABLE_JIT parity | `test_interpreted_append_matches_compiled_append_byte_for_byte` |
| Ledger replay mapping | `test_ledger_replay_of_recovered_records_matches_direct_ledger_state`, `test_ledger_records_rejects_*` |
| SIGKILL during bursts (20 trials; 10,000 in the probe) | `test_sigkill_during_append_bursts_recovers_every_published_record` |

## Journal mirror and state checksum (`risk/ledger_mirror.py`, `risk/ledger_checksum.py`, not wired)

`LedgerMirror` replays the kernel ledger journal (64-byte records, 8 little-endian
int64 words, `MAP_SHARED` ring; spec: `w0 seq, w1 op, w2 order_id, w3 packed, w4 qty,
w5 price, w6 ts_ns, w7 commit = seq ^ 0x5A5A5A5A5A5A5A5A`) into an unchanged
`PendingExposureLedger`, off the hot path, and checks it at every `CHECKPOINT`.
Nothing constructs it yet; the production wiring passes the StormGuard HALT trigger
as `on_halt`.

```text
 kernel writer --> [ring: slot (seq-1) % capacity] --read-only--> RingJournalSource
                                                                      |
              drain(max_records) <-- bounded batch, never waits ------+
                  |  ADMIT/MARK_SENT/ACK/... -> PendingExposureLedger (unchanged)
                  |  CHECKPOINT: state_checksum(mirror) == w3 and state_seq == w4 ?
                  +--X--> HaltRequest(reason) --> on_halt(...)  once per epoch
```

- Source: `RingJournalSource(buffer)` takes a `bytearray`, `bytes`, `memoryview` or
  `mmap`; slot count is `len // 64`. It only reads, so a read-only buffer works and
  the producer is never slowed. A slot is read twice and used only if both reads
  agree; otherwise it counts as in flight.
- Bounded work: `drain(max_records=256)` applies at most that many records per call and
  returns the number applied. A CHECKPOINT costs one pass over the seeded
  (strategy, symbol) pairs. Run it from one thread or task.
- HALT reasons (exactly one `HaltRequest` per epoch, then the mirror stops consuming):
  `divergence`, `gap` (skipped sequence, empty slot before a committed one, writer
  lapped the reader), `reorder` (sequence out of order or repeated), `torn_middle`
  (invalid commit word with later records committed), `torn_tail` (invalid tail record
  older than `torn_tail_grace_ns`, default 1 s), `unknown_op`, `decision_mismatch`
  (the ledger raised on a committed record, including `ExposureLimitError` on ADMIT),
  `bad_record` (malformed scope word, unknown index, non-monotonic order id, bad deal
  id). A callback that raises is logged and retried at the next `drain` until it
  returns once. `rearm()` starts a fresh epoch; the automatic recovery path calls it
  after the broker snapshots are accepted, the mirror never rearms itself.
- Metrics and logs: HALT logs `ledger_mirror_halt` and sets
  `circuit_breaker_state{component="ledger_mirror"}` to 1. After every drain the lag is
  exported to the existing `bus_consumer_lag` gauge: `consumer="ledger_mirror"` is
  records behind (committed, unapplied records, found with O(log capacity) probes) and
  `consumer="ledger_mirror_ns"` is the clock minus the writer `ts_ns` of the oldest
  unapplied record. The writer `ts_ns` and the injected clock must share a time
  domain. Dedicated metrics (`ledger_mirror_lag_records`, `ledger_mirror_lag_ns`,
  `ledger_mirror_halt_total`) need `observability/metrics.py`, outside this packet.

### Op interpretation (assumptions to confirm with the journal writer and kernel ledger)

| Op | Ledger call | Fields used |
|---|---|---|
| ADMIT | `admit(scope, qty, limits)` | order_id, w3 scope, qty; limits from `MirrorConfig`; `reduce_only` is not replayed |
| MARK_SENT, REJECT_UNSENT | `mark_sent`, `reject_unsent` | order_id |
| ACK, TERMINAL | `ack`, `terminal` | order_id, qty = cumulative filled, -1 = none/unknown |
| OBSERVE_DEAL | `observe_deal` | order_id, qty, **w5 = deal id** (not a price) |
| BEGIN_APPLY, FINISH_APPLY, FAIL_APPLY | same names; the incident id is looked up in the mirror ledger | order_id, w5 = deal id |
| RESOLVE | `mark_unknown` if still begun, then `resolve` | order_id, w5 = deal id, qty 1 applied / 0 not applied |
| ORPHAN | `orphan(account, symbol, deal, qty)` | w3 symbol_idx (0xFFFF = unknown), qty, w5 = deal id |
| FREEZE, UNFREEZE | mirror-side symbol freeze; ADMIT on a frozen symbol is a mismatch | w3 symbol_idx |
| ABORT_UNCALLED | `reject_unsent` while reserved, else `terminal(cumulative=0)` | order_id |
| SEED_POSITION | `set_strategy_position` + `set_position` | w3 scope, qty (signed) |
| CHECKPOINT | compare checksum and state sequence | w3 checksum, w4 state sequence |
| EPOCH_START | marker, valid only as seq 1 | none |

The state sequence counts applied records except CHECKPOINT and EPOCH_START. A ledger
call that returns `None` (an idempotent duplicate) is not a mismatch; the CHECKPOINT
comparison catches real divergence. Orders the ledger reclaimed are dropped from the
mirror's order map once it exceeds twice `order_capacity`; a later record for such an id
is counted in `skipped_reclaimed` and ignored. The mirror ledger must use the same
capacities as the writer (`ledger_capacities`).

### Checksum (`risk/ledger_checksum.py`)

One definition shared by the mirror and the kernel ledger. Canonical state, version 1:
one row per (strategy_idx, symbol_idx) with any non-zero value, sorted ascending by
that pair, exactly 7 signed int64 words per row, in this order:

```text
strategy_idx, symbol_idx, position, buy_working, buy_unapplied, sell_working, sell_unapplied
```

All-zero rows are omitted; a single account is assumed. The hash starts at
`SEED = 0x4C45444745523031`, absorbs `CHECKSUM_VERSION` (1), the row count, then every
row word in order with `mix(h, w)`: `x = (h ^ w) + 0x9E3779B97F4A7C15`,
`x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9`, `x = (x ^ (x >> 27)) * 0x94D049BB133111EB`,
`h = x ^ (x >> 31)`, all modulo 2**64 on the two's-complement image of each word. The
result is reinterpreted as signed int64 and stored in CHECKPOINT w3. It uses only
integer arithmetic, so it is independent of `PYTHONHASHSEED` and portable to Numba.
Pinned vectors: empty state `5616593178511064727`; positions `{(0,1):-3,(1,0):2}` with
buckets `{(0,1,BUY):(5,2),(0,1,SELL):(0,1),(2,2,SELL):(7,0)}` give `3063281284804317549`.

| Behavior | Test |
|---|---|
| Pinned vectors, ctypes reference, order independence, zero rows omitted | `tests/unit/test_ledger_checksum.py`: `test_sample_state_checksum_is_pinned_and_matches_reference`, `test_checksum_ignores_dictionary_insertion_order`, `test_checksum_omits_all_zero_rows` |
| Same value across processes and hash seeds | `test_checksum_is_identical_across_processes_and_hash_seeds` |
| Clean stream (plain, wrapped ring, mmap, read-only) does not HALT | `tests/unit/test_ledger_mirror.py`: `test_clean_stream_applies_every_record_without_halt`, `test_clean_stream_through_wrapped_ring_has_no_halt`, `test_clean_stream_over_mmap_source_has_no_halt`, `test_read_only_source_is_consumed_without_writes` |
| Divergence, gap, reorder, torn middle, unknown op HALT exactly once with a reason | `test_injected_divergence_halts_exactly_once_with_reason`, `test_gap_in_sequence_halts_exactly_once`, `test_reordered_records_halt_with_reorder_reason`, `test_torn_middle_record_halts_immediately`, `test_unknown_op_halts_with_reason` |
| Torn tail waits for the grace period | `test_torn_tail_waits_for_grace_then_halts`, `test_tail_record_completed_inside_grace_is_applied` |
| Ledger refusal is a decision mismatch | `test_admission_above_limit_is_a_decision_mismatch`, `test_transition_the_ledger_refuses_is_a_decision_mismatch` |
| Lag records and ns exported | `test_lag_records_and_ns_are_exported_after_each_drain` |
| Bounded batch per call | `test_drain_applies_at_most_max_records_per_call` |
| Failed HALT callback retried; rearm | `test_halt_callback_failure_is_retried_until_delivered`, `test_rearm_starts_a_fresh_epoch_after_halt` |
