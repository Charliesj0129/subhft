# P0 unit 06 — Reconciliation Engine

Kernel results cover the stated synthetic input domain, not broker completeness,
service scheduling, state publication, or settlement. Production status requires
proof on the production Python path. The repository inline-thread pytest plugin used below
is a local test fixture, not an executor-thread concurrency test; it replaces `asyncio.to_thread`
with an inline call to avoid a sandbox teardown hang.

On 2026-12-13, `.venv/bin/python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000`
ran 1,000,000 comparisons over 256 repeated eight-symbol scenarios during CI.
Both implementations agreed with the snapshot oracle and all reduce-only
decisions matched. Snapshot P99 was 3,345 ns for the kernel and 24,485 ns for
Python. Reduce-only P99 was 2,993 ns for the kernel and 3,699 ns for the Python
policy. These measurements exclude broker fetch and runtime publication.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
| --- | --- | --- | --- | --- | --- | --- |
| 可比較快照對帳一致率 | 100% | `uv run python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000` | 1,000,000 eight-symbol comparisons; kernel and Python each 0 mismatches against dictionary oracle; 256 repeated scenarios | MET | NEEDS_BROKER | Multiple local accounts now make a sample untrusted; broker account attribution and completeness remain unproven. Local comparator results do not prove a complete live snapshot. |
| 未解決 Position Drift（核對窗口結束） | 0 lots | `PYTHONPATH=scripts/roadmap UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 2 -p unit06_inline_threads tests/unit/test_unit06_unproven_corrections.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_broker_snapshot.py tests/unit/test_reconciliation*.py tests/unit/test_startup_recon*.py tests/unit/test_position_store_unit.py tests/unit/test_position_recovery.py --no-cov --tb=short` | 231 tests passed in the broader suite; end-of-window drift not measured | NEEDS_BROKER | NEEDS_BROKER | A defined window and authoritative broker executions or settlement are required; holds do not resolve drift. |
| 未解決資金差異 | 0 NTD | `UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 2 tests/unit/test_daily_reconcile.py --no-cov --tb=short` | 10 tests passed; cash difference not measured | NEEDS_BROKER | NEEDS_BROKER | Requires authoritative cash and settlement data and cash reconciliation. |
| 收到可信快照後 Drift 偵測 P99 | ≤1 ms | `uv run python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000` | P50 396 ns, P99 1,587 ns, P99.99 48,560 ns; 1,000,000 samples | MET | NEEDS_PROD | Eight aligned symbols; kernel only. Trust checks, alignment, broker acquisition and scheduling excluded. |
| 本地 Reduce-only 生效 P99 | ≤10 μs | `uv run python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000` | P50 348 ns, P99 1,829 ns, P99.99 50,852 ns; 1,000,000 samples; 0 policy mismatches | MET | NEEDS_PROD | Isolated activation and policy decision; publication to the real controller and order path is excluded. |
| 錯誤自動修正部位 | 0 | `UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 0 tests/unit/test_unit06_unproven_corrections.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_broker_snapshot.py --no-cov --tb=short` | 30 focused tests passed, covering speculative corrections, settlement and recovery races; no full defect count | NOT_MET | NOT_MET | Sim expiry now halts without settlement evidence; speculative periodic correction remains suspended. A complete independent count across correction and recovery paths has not been run. |
| Broker State Unknown 誤判為空倉 | 0 | `UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 0 tests/unit/test_unit06_unproven_corrections.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_broker_snapshot.py --no-cov --tb=short` | 30 focused tests passed, covering invalid, partial, racing, unavailable and multiple-account snapshots; no full defect count | NOT_MET | NOT_MET | Checkpoint-only recovery halts when broker unavailable. An empty list without broker completeness metadata remains indistinguishable from a complete empty book. |
| 可證明差異自動修復成功率 | 100% | `UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 0 tests/unit/test_unit06_unproven_corrections.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_broker_snapshot.py --no-cov --tb=short` | No independent proof protocol or measured repair count | NEEDS_BROKER | NEEDS_BROKER | Requires attributable broker fills or settlement and race-safe application; speculative repair is suspended. |
| 開盤前部位驗證率 | 100% | `PYTHONPATH=scripts/roadmap UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 2 -p unit06_inline_threads tests/unit/test_unit06_unproven_corrections.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_broker_snapshot.py tests/unit/test_reconciliation*.py tests/unit/test_startup_recon*.py tests/unit/test_position_store_unit.py tests/unit/test_position_recovery.py --no-cov --tb=short` | 231 tests passed in the broader suite; required live sessions/accounts not measured | NEEDS_BROKER | NEEDS_BROKER | Local tests cannot establish all required live accounts or sessions. |
| 收盤後交易帳本驗證率 | 100% | `UV_CACHE_DIR=/tmp/uv-unit06 uv run --no-sync pytest -q -n 2 tests/unit/test_daily_reconcile.py --no-cov --tb=short` | 10 local tests passed; required sessions/accounts not measured | NEEDS_BROKER | NEEDS_BROKER | Complete broker executions and post-close ledger verification required. |

## Boot hold and broker snapshot validation

The adapter and boot recovery now require a list of open orders at the broker
boundary. Empty strings, mappings, tuples and missing rows cannot certify that
there are no working orders. Unknown-terminal reconciliation also holds all
reservations when even one listed order lacks a usable identity.

The coordinator checks for a valid nonnegative integer backlog and an unchanged
fill generation before releasing the boot hold. After asynchronous hotpath
preparation it obtains a fresh broker snapshot. Stopping during preparation,
an unavailable or changed book, a new fill and queued callbacks keep the hold.
The regression suite uses broker doubles and a virtual clock.

A local run of `.venv/bin/python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000`
compared 256 synthetic scenarios over eight symbols. Across 1,000,000 samples
the kernel, Python comparison and reduce-only policy each had zero mismatches.
This excludes broker acquisition, durable state and live account reconciliation.


## Local broker-boundary rerun on 2026-12-14

`uv run --no-sync python scripts/roadmap/unit06_snapshot_shadow.py --samples 1000000`
compared one million eight-symbol snapshots across 256 scenarios. The kernel,
Python comparator and reduce-only policy each had zero mismatches.

| Path | P50 ns | P99 ns | P99.99 ns |
|---|---:|---:|---:|
| Kernel snapshot | 1,138 | 4,351 | 12,051,588 |
| Python snapshot | 12,473 | 43,789 | 24,037,215 |
| Kernel reduce-only | 843 | 6,477 | 12,055,140 |
| Python policy | 1,487 | 9,538 | 12,088,609 |

The shared-host run excludes upstream fetching and state publication.
`uv run --no-sync python -m pytest --no-cov -q tests/unit/test_broker_worker_adapter.py tests/unit/test_broker_worker_pool.py tests/unit/test_broker_worker_shutdown.py tests/unit/test_phantom_broker_lookup.py tests/unit/test_phantom_order_reconciliation.py tests/unit/test_unit06_broker_snapshot.py tests/unit/test_unit06_snapshot_integrity.py tests/unit/test_unit06_unproven_corrections.py tests/unit/test_daily_reconcile.py`
passed 107 tests. These local checks cannot establish actual broker rate
compliance, phantom resolution, or zero position and cash drift. Acceptance
requires authoritative snapshots aligned to the ledger cut, pre-open and
post-close records, and reconciliation outcomes including unresolved items.
No broker connection was made.

## Books that disagree are kept, not replaced (2026-12-25)

A broker/platform position difference no longer lets boot recovery load the broker's quantity.
HALT holds, only cancels are sent, both books are written to the `reconciliation_mismatch` latch, and
a person confirms before that latch can end; loading the broker's quantities needs a separate approval
(`--adopt-broker`). See `tests/unit/test_position_conflict.py` and the
[operations lessons](../../runbooks/README.md#halt-and-re-arm).

可證明差異自動修復成功率 stays open: only a late fill and a settled contract are resolved without a
person. No repair from the broker's deal list exists.

## Fills a crash lost are repaired from the broker's deal records (2026-12-25)

This replaces the last sentence above for Shioaji at boot. A checkpoint now lists the deals its
positions contain, and boot recovery applies the listed broker deals it lacks when they have full
identity, one strategy in the platform's order records, and explain the difference for every symbol.
Everything else stays a conflict for a person.

`tests/unit/test_proven_repair.py` runs the real store, checkpoint, verifier, router and coordinator
against a simulated broker: a fill lost by a crash, each kind of missing proof, a crash at each step,
and 120 random histories checked against a separately written book.

Not established: the content and completeness of `order_deal_records` from the live broker, and any
measured repair count. Fubon lists no single deals, so it keeps the conflict. No broker connection was
made, and no status above changes.
