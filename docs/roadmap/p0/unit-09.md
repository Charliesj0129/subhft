# P0 unit 09: Recorder / WAL

Targets are from `docs/roadmap/metrics-spec-t3.md`, section 09. Measurements
below are local, on `/tmp` (ext4); they are not production acceptance evidence.
`NOT_MET` includes unmeasured or insufficiently scoped claims. A passing test
for a particular failure mode does not prove a universal zero or 100% target.
Each of the 13 rows was reclassified against the two independent acceptance
columns: local results do not imply production acceptance, and a known defect
on the production Python path remains `NOT_MET` in that column.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---|---|---|---|---|---|
| 關鍵交易資料永久遺失 | 0 | `PYTHONPATH=scripts/roadmap/unit09_poll_selector UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09_wal_write_collision.py tests/unit/test_unit09_emergency_wal_atomic.py tests/unit/test_batcher_emergency_fsync.py tests/unit/test_batcher_emergency_wal.py tests/unit/test_unit09_wal_filename_order.py tests/unit/test_recorder_loader_edge.py tests/unit/test_wal_resilience.py tests/unit/test_unit09_wal_flush_cancel.py tests/spec/test_replay_safety_contract.py` | 73 tests passed; global loss not measured | NOT_MET | NOT_MET | Direct and batch WAL writers refuse to overwrite an existing file; failed batch writes retain rows for retry. Emergency WAL is published only after file fsync and uses a unique name; collision and incomplete-publication regressions failed before the fixes. The command uses a local test-only selector with bounded 10 ms polling because executor wakeups can hang in this sandbox. WAL-first can reject on pressure or repeated errors; content dedup may suppress legitimate identical batches. |
| WAL Replay 資料一致率 | 100% | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000`; `.venv/bin/python scripts/roadmap/t3_wal_crash_cases.py cases --count 3340000 --seed 101 --workers 3 --directory /dev/shm` | 100,000 rows, 0 mismatches for synthetic orders. 2026-12-25: 10,020,000 recovery cases (seeds 101 to 103) on binary market-data segments, 0 failed | NOT_MET | NOT_MET | Versioned batch format and one synthetic schema; no ClickHouse or fault injection. The 2026-12-25 campaign covers only the binary market-data format, which is off by default (`HFT_WAL_BINARY_MARKET_DATA`); the JSON files that carry orders and fills have no campaign of that size. |
| WAL Recovery 重複入帳 | 0 | `PYTHONPATH=/tmp/unit09-poll-wakeup UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest -q -n 2 --cov-reset --cov=hft_platform.recorder._loader_replay --cov-report=term-missing --cov-fail-under=80 tests/unit/test_unit09_idempotent_replay.py` | 133 cases in 7.28 s; replay helper 100% line/branch coverage, including 39 actual replay-process exits at 13 boundaries for WAL, batch WAL and DLQ; 0 duplicate synthetic order rows | NOT_MET | NOT_MET | Replay uses a destination/content insert token and shared WAL/DLQ marker guard. Failed marker writes retain the source. Protection requires the 10,000-block ClickHouse window until the marker is acknowledged; the marker TTL is 30 days. Global zero duplicates is not established. See the offline engine measurements below. |
| Recorder 吞吐量 | 10M/s | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000`; `.venv/bin/python scripts/roadmap/t3_wal_throughput.py --directory /tmp --writers 4 --loaders 4` | 586,703 rows/s (2026-12-14). 2026-12-25, binary segments, four writers, idle host: 7,156,651 rows/s with incremental books, 3,508,358 rows/s with every level redrawn | NOT_MET | NEEDS_PROD | Real versioned batch WAL writer including file and directory fsync; excludes queue and full recorder. The binary run measures only the write stage and spends 72% of writer time in fsync. Through the real recorder, measured on a busy host, the rate was 37,000 to 116,000 rows/s. |
| WAL Replay 吞吐量 | 10M/s | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000`; `.venv/bin/python scripts/roadmap/t3_wal_throughput.py --directory /tmp --writers 4 --loaders 4` | 260,993 rows/s (2026-12-14). 2026-12-25, binary segments, four loaders, idle host: 19,033,737 rows/s incremental, 13,548,860 rows/s redrawn, no wrong or lost row | NOT_MET | NEEDS_PROD | Local integrity check, JSON parsing and archive with stub insertion; excludes ClickHouse. The binary format passes 10M/s with a stub insertion, but it is off by default and covers market data only; default JSON files remain at the 2026-12-14 rate. |
| WAL fsync P99 | ≤500 μs | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_fsync_parallel.py --directory /tmp --samples 1000000 --workers 8`; `.venv/bin/python scripts/roadmap/t3_wal_fsync_floor.py --directory /tmp --seconds 20` | 1,000,000 samples, 1,068.93 s; P50 9,180.429 μs, P99 22,383.176 μs, P99.99 101,133.852 μs. 2026-12-25 idle host, single writer: 512-byte direct write plus fsync P50 2,200 μs, P99 4,017 μs over 8,278 samples; the recorder commit of 1,812 rows P50 10,080 μs, P99 41,903 μs over 2,387 samples | NOT_MET | NEEDS_PROD | Eight writers overwrite one byte before each file fsync; /tmp ext4, concurrent local test and fsync load, no CPU isolation. Subsequent single-writer pilot (`UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_fsync.py --directory /tmp --samples 10000`) gave P50 4,107.301 μs, P99 8,382.577 μs, P99.99 55,202.100 μs; it is below 1M samples. Neither run establishes the hardware limit or justifies relaxation. On this virtual disk about 0.01% of bare fsyncs finish within 500 μs, so the target needs another storage device, not only other code. The 2026-12-25 runs are below 1M samples. |
| DB 故障緩衝能力 | 30 天 | `df -h /tmp` | 770 GiB available at measurement; no representative ingest rate or 30-day outage test | NOT_MET | NEEDS_PROD | Capacity depends on rate, reserve, retention, and deployed filesystem. |
| Replay 速率／正常寫入速率 | ≥20× | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000`; `.venv/bin/python scripts/roadmap/t3_wal_throughput.py --directory /tmp --writers 4 --loaders 4` | Local replay / batch WAL write ≈0.445×. 2026-12-25, binary segments, idle host: 1,178 to 1,655× the 11,500 rows/s design rate, 2.66 to 3.86× the highest measured write rate | NOT_MET | NEEDS_PROD | Neither measurement includes full production services; not a production ratio. The owner decided on 2026-12-25 that the normal write rate is the design rate, 11,500 rows/s. The ratio is still not met: the binary format is off by default and holds market data only, and the insertion is a stub. It needs a run with the default JSON files, orders and fills included, into a local ClickHouse. |
| 靜默資料毀損 | 0 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09_dlq_marker_corruption.py tests/unit/test_unit09_missing_batch_header.py tests/unit/test_unit09_corrupt_replay.py` | 39 tests passed, including missing batch headers, invalid table names and damaged DLQ metadata markers; global corruption not measured | NOT_MET | NOT_MET | Malformed batch headers are quarantined and damaged DLQ markers refuse replay. New batch and emergency files carry versioned integrity digests; an emergency row corruption regression failed before the fix. Legacy files, missing files, and removal of all integrity metadata remain unprotected. |
| 已承諾持久化事件 RPO | 0 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_crash_probe.py --directory /tmp --cases 1000` | 1,000 process-crash cases, 333 replayed rows, 0 mismatches | NOT_MET | NOT_MET | Not power-loss testing; WAL-first add may acknowledge in-memory buffering before fsync. A failed or first directory fsync is no longer incorrectly throttled (13 focused tests in the data-loss row); coalesced syncs remain outstanding until completed and fsync may be disabled. |
| Crash Recovery Tests | 10^7 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_crash_probe.py --directory /tmp --cases 1000`; `.venv/bin/python scripts/roadmap/t3_wal_crash_cases.py cases --count 3340000 --seed 101 --workers 3 --directory /dev/shm` | 1,000 abrupt exits, 333 published files replayed, 0 failures in 21.699 s (2026-12-14). 2026-12-25: 10,020,000 cases over 13 crash and damage states (seeds 101, 102, 103), 0 failed; separately 2,604 SIGKILLs of real writer and loader processes, 0 failed | NOT_MET | NEEDS_PROD | Only 0.01% of the required count. Synthetic orders with a local insertion stub. No power loss or ClickHouse failure. The 2026-12-25 cases put a binary market-data segment into a state that a crash can leave, in memory, and run the real loader. They do not cover JSON files, orders, fills or power loss, so the count is not met for the whole recorder. |
| 磁碟空間耗盡前預警 | 72 h | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09_disk_forecast.py tests/unit/test_disk_monitor.py tests/unit/test_disk_monitor_hysteresis.py tests/unit/test_recorder_disk_monitor.py` | Synthetic constant-rate case warns at 72 h; arbitrary rates not demonstrated | NOT_MET | NOT_MET | Local free-space trend emits a warning including WAL's configured reserve; two-sample estimates cannot predict bursts or guarantee 72 h advance notice. |
| 備份還原 Hash 一致性 | 100% | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_backup_probe.py --directory /tmp --rows 100000` | 62/62 WAL files matched after backup and restore; 0 hash mismatches | MET | NEEDS_PROD | Local temporary-directory file copies of synthetic orders only; no production backup system or disaster recovery tested. |

The process-crash probe uses actual `_write_sync_atomic` with independent checks
of the on-disk JSON. It does not simulate kernel, power, or filesystem crashes.
No kernel or wiring is enabled by this unit. Benchmarks do not justify a target
relaxation: there is no evidence that further implementation improvements cannot
meet the targets.

New batch WAL files use version 2 section headers with the actual number of
rows and a SHA-256 digest over table, count, and row bytes per section,
including split files. Legacy headers remain readable without integrity
validation; existing legacy loaders ignore the additional header fields. New
headers additionally bind section order and count with a file-level digest;
older version 2 headers lack that protection.
Retained DLQ and corrupt files can increase disk consumption, so disk
capacity must be monitored and recovery performed operationally. A failed
multi-file flush may already have written earlier files before retry; the
separate ClickHouse dedup marker is not an atomic exactly-once protocol;
the replay insert token bridges its crash window only while ClickHouse
remembers the block.
New DLQ files include a digest of table, row count, and serialized rows, and
their table must agree with the filename. Legacy DLQ files lack that digest.
Cancelled asynchronous batch flushes now wait for the executor write to
finish before propagating cancellation, even if cancellation is repeated. A
failed write is merged back for retry; a successful write is not requeued.
Consequently shutdown can wait indefinitely for a stuck filesystem write;
this change does not make in-memory WAL-first admission durable or solve
partial multi-file writes.

On an insert failure the loader keeps the original WAL for retry rather than
also creating a replayable DLQ copy. Existing DLQ files now pass through the same content guard as WAL. Copies
outside both dedup retention windows still need manual reconciliation. WAL and DLQ archiving refuse a same-name destination and retain
the source; a failed archive directory fsync can leave both copies and similarly
requires reconciliation. ClickHouse insertion and the dedup marker remain separate operations;
the deterministic insert token protects retries within its retention window.

Single-table WAL filenames now preserve the epoch-nanosecond timestamp when a
sequence suffix is present, including legacy `trades` and audit tables. Strict
ordering can still quarantine genuinely late files, and older filenames with an
ambiguous numeric table suffix cannot always be distinguished from new names.
Directory-fsync throttling records only completed successful syncs, under a lock;
it is still not a per-write durability guarantee when throttling is configured.

Emergency dumps now use versioned integrity headers and exclusive publication,
with file and directory fsync. A crash can leave a `tmp*.tmp` file for the
existing startup sweep. New publication requires hard-link support on the WAL filesystem.

On 2026-12-13, `uv run pytest -q --no-cov --tb=short tests/unit/test_unit09_retry_single_source.py tests/unit/test_unit09_directory_sync_coalescing.py tests/unit/test_unit09_recorder_single_copy.py`
passed 26 cases. Batch retention prevents a second emergency copy. Failed
emergency writes requeue only before publication. Failure after publication
reports degraded health while preserving the one visible copy. Emergency I/O
and the final direct directory sync run outside the event loop. Repeated
cancellation waits for the emergency result before propagating cancellation.
A published buffer is released once. Unpublished rows return to the active
buffer for retry. See `tests/unit/test_unit09_recorder_single_copy.py`. The direct
writer syncs after waiting for in-flight inserts. A pending directory sync is
still vulnerable to a crash before the next sync.

`.venv/bin/python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000`
replayed all 100,000 synthetic rows from one file with zero mismatches.
Write throughput was 1,674,320 rows/s and replay 1,581,413 rows/s with a
local sink. Both are below 10M/s.

The opt-in test-only selector above is
`scripts/roadmap/unit09_poll_selector/sitecustomize.py`.


## Local process-crash rerun on 2026-12-14

The probe now refuses to run with file fsync disabled and checks the
directory-sync return value. The child must exit at its assigned boundary.
Of the 1,000 cases, 334 exited before file sync and 333 after file sync but
before publication. None left a published file. The other 333 exited after
directory sync. The parent checked JSON equality, then used the WAL loader
with an in-memory insert stub. Each published file delivered one matching
row and moved to the archive. The probe does not test a crash between
database insertion and acknowledgement, nor does it establish zero RPO.

A separate 100,000-row batch on this shared host wrote 586,703 rows/s and
replayed 260,993 rows/s with no mismatches. The replay sink was local.

Replay idempotence verification (2026-12-05)
------------------------------------------

The retained draft migration
`src/hft_platform/migrations/clickhouse/20261204_001_enable_insert_dedup_window.sql`
is necessary: plain MergeTree defaults to a zero non-replicated deduplication
window, so sending a token alone silently admits duplicates. It only enables
10,000 remembered blocks on the existing source and materialized-view target
tables. No new table is needed. The committed migration was preserved byte for
byte; no older migration was modified and no production schema was changed.
Loader schema initialization failure now disables replay rather than silently
continuing without the required settings.

Command:
`UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_dedup_token_probe.py --directory /tmp`

Measured with offline `clickhouse-local` 25.12.1.243, applying all repository
migrations to fresh temporary paths and restarting the engine between inserts:
**10 measurements, 0 mismatches**. This exercises real storage engines through
SQL settings, not the HTTP client or a running ClickHouse service.

| Case | Measured result |
|---|---|
| Window disabled, same token, two sends of two rows | 4 stored rows |
| Migration enabled, same token, two sends of two rows | 2 stored rows |
| Same token sent again with different content | Still 2 rows: token identity must bind the content |
| First block accepted, then full resend of two blocks | 2 stored rows |
| Dependent materialized-view dedup enabled, two sends of three ticks | 3 aggregated ticks |
| Same view setting disabled | 6 aggregated ticks, despite only 3 source rows |
| Window of two blocks, first token resent after three others | 5 stored rows: eviction permits duplicates |
| Same token sent to two partitions | 2 stored rows: partition changes bypass dedup |
| Real replay formatter, future source timestamp, two restart clocks | 1 stored row: persisted partition remains stable |

Before/after evidence uses the final test file against historical recorder
sources exported with `git show` into independent `/tmp` namespace-package
copies. Repository files and git state were not reverted:

| Source under test | Exact local command | Result |
|---|---|---|
| Draft HEAD (`d279edf5b`) | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python /tmp/unit09_replay_before.py HEAD` | 20 failed, 113 passed, 6.08 s |
| Pre-draft (`41a6f3421`) | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python /tmp/unit09_replay_before.py 'HEAD^'` | 56 failed, 77 passed, 6.18 s |

The temporary runner loads the historical `_loader_batch.py`, `_loader_ch.py`,
`_loader_dlq.py` and `loader.py`, retaining the draft replay helper for the
final tests' imports. Both historical runs returned pytest exit code 1 as
expected. The pre-draft crash-between-insert-and-marker case stored
`['one', 'two', 'one', 'two']` instead of `['one', 'two']`. The draft additionally
failed source-retention and stable-formatting checks. No existing crash or
row-count assertion was removed; marker-failure tests now also require that
unacknowledged work remain replayable. The schema-failure assertion now requires
an unusable client.

The same real-engine probe against the draft formatter also fails:
`PYTHONPATH=/tmp/unit09-before-HEAD UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_dedup_token_probe.py --directory /tmp`
returned exit code 1, `10 measurements, 1 mismatches`, storing 2 rows rather than
1 after the two restart clocks. The fixture has a persisted ingest timestamp
older than the future exchange timestamp; it forces future validation on, so
moving clamping changes the actual partition on the draft path.

The final focused suite has 133 cases, including lost insert responses, partial
blocks, batch-section recovery, copied WAL/DLQ content, marker lookup/write
failures, missing timestamps, and actual `os._exit(79)` at these boundaries:

```text
WAL / batch WAL / DLQ
  -> before/after _is_duplicate
  -> before insert / after first block / after insert
  -> before/after _record_dedup
  -> before/after os.link -> before/after os.fsync -> before/after os.unlink
  -> archive

insert failure or unacknowledged marker -> retain source -> retry same token
schema failure -> ch_client = None -> insert (never reached)
```

The 39 process-exit cases use a disk-backed simulated ClickHouse acceptance
state and real loader/archive code. They model process death, not power loss,
filesystem crashes or terminating a live ClickHouse server. Existing safe
pre-insert and post-marker boundaries remain controls; they already passed
before the fix and are not claimed as newly failing regressions.

Replay keeps persisted timestamps and does not clamp future exchange timestamps
to the current replay clock. If a formatter would synthesize a timestamp, replay
refuses the insert and retains the source for repair, avoiding changed partitions
or immediate TTL expiry from an invented epoch value. Direct formatter callers
keep their current-time fallback. Prices remain scaled integers.

The guarantees are bounded: dedup must be enabled; insert block order, client
block sizing and schema must remain stable across attempts; retries without a
confirmed marker must happen before token eviction. A marker lasts 30 days, not
forever. Pre-existing identical-content suppression can still conflate legitimate
identical batches, and fragmented/overlapping copies with different content
hashes are not row-level deduplication. The global targets therefore remain
`NOT_MET`.

Sandbox verification uses an external, test-only polling loop at
`/tmp/unit09-poll-wakeup/sitecustomize.py` because ordinary asyncio executor
wakeups stalled. It polls at most every 10 ms without a socketpair; the minimal
executor roundtrip completed in 1.5 ms with the helper. No production loop or
repository helper was changed.


Final local validation:

| Check | Exact command | Result |
|---|---|---|
| Recorder, loader, WAL, batcher, unit-09, replay contract and scale-out | `PYTHONPATH=/tmp/unit09-poll-wakeup UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09*.py tests/unit/test_recorder*.py tests/unit/test_loader*.py tests/unit/test_wal*.py tests/unit/test_batcher*.py tests/spec/test_replay_safety_contract.py tests/integration/test_wal_loader_scale_out.py` | 1183 passed in 167.21 s |
| Focused crash/retry suite and new helper coverage | `PYTHONPATH=/tmp/unit09-poll-wakeup UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest -q -n 2 --cov-reset --cov=hft_platform.recorder._loader_replay --cov-report=term-missing --cov-fail-under=80 tests/unit/test_unit09_idempotent_replay.py` | 133 passed in 7.28 s; 100% line/branch coverage for `_loader_replay.py` |
| Ruff | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync ruff check src/hft_platform/recorder tests/unit/test_unit09_idempotent_replay.py tests/unit/test_recorder_loaders_coverage.py scripts/roadmap/unit09_dedup_token_probe.py` | All checks passed |
| Formatting | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync ruff format --check src/hft_platform/recorder tests/unit/test_unit09_idempotent_replay.py tests/unit/test_recorder_loaders_coverage.py scripts/roadmap/unit09_dedup_token_probe.py` | 25 files already formatted |
| Full quality gate attempt | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_TOOL_DIR=/tmp/unit09-uv-tools UV_TOOL_BIN_DIR=/tmp/unit09-uv-bin UV_OFFLINE=1 UV_NO_SYNC=1 make check` | BLOCKED at dependency-boundary: import-linter unavailable in offline cache; preceding full lint, mypy, discipline (0 blocking, 1154 warnings) and float gate passed |
| Test hygiene and agent docs | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 UV_NO_SYNC=1 make test-hygiene-check agent-docs-check` | Passed; 9 existing assertion advisories, 0 critical; agent docs 0 errors, 1 tolerated known drift |
| Migration preservation | `git diff --exit-code HEAD -- src/hft_platform/migrations/clickhouse` | Exit 0, no changes |
| Diff whitespace | `git diff --check` | Exit 0 |

All 43 filesystem paths and glob patterns in this document were checked
and resolve to existing files or directories.
`make check` is not claimed as passing. Full repository tests, `make ci`,
repository-wide coverage, the HTTP-backed writer smoke test and production
checks were not run: this task is offline, and the dependency boundary tool is
unavailable locally. The supplied migration still needs normal deployment
review and application before relying on insert tokens in a deployed instance.
