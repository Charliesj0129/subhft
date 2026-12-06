# Pending exposure ledger core

`src/hft_platform/risk/pending_exposure.py` is an unwired, synchronous,
single-owner reference core. It does not change risk-engine, gateway, adapter,
execution, broker or kernel behavior. Its public behavior is exercised in
`tests/unit/test_pending_exposure.py`.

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


## Durable journal (`risk/ledger_journal.py`, not wired)

`LedgerJournal` persists the records this ledger returns, in sequence, with one
writer thread doing group commit. Nothing in the services constructs it yet.

- The owner loop calls `append(record)` (no IO; stores a reference in a
  preallocated power-of-two ring and sets a `threading.Event`), then
  `await wait_durable(seq)` before the external action the record guards
  (dispatch after `mark_sent`, PositionStore after `begin_apply`). All waiters
  of one batch share one future; a cancelled waiter does not cancel the others.
- The writer drains every pending record, encodes with msgspec, issues one
  `os.write`, and at `durability="fsync"` (default) one `fdatasync` per batch;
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