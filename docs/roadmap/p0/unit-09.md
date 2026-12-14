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
| WAL Replay 資料一致率 | 100% | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000` | 100,000 rows, 0 mismatches for synthetic orders | NOT_MET | NOT_MET | Versioned batch format and one synthetic schema; no ClickHouse or fault injection. |
| WAL Recovery 重複入帳 | 0 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09_retry_single_source.py` | Failed insert followed by WAL retry creates no replayable DLQ copy in two formats; global duplicates not measured | NOT_MET | NOT_MET | Regression failed before the fix. Insert and dedup marker remain separate operations; a crash between them can duplicate rows. Existing DLQ copies may duplicate pending or already inserted WAL and DLQ replay bypasses dedup. The single-copy regressions below now cover retained batches and emergency publication failures. |
| Recorder 吞吐量 | 10M/s | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000` | 586,703 rows/s (2026-12-14) | NOT_MET | NEEDS_PROD | Real versioned batch WAL writer including file and directory fsync; excludes queue and full recorder. |
| WAL Replay 吞吐量 | 10M/s | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000` | 260,993 rows/s (2026-12-14) | NOT_MET | NEEDS_PROD | Local integrity check, JSON parsing and archive with stub insertion; excludes ClickHouse. |
| WAL fsync P99 | ≤500 μs | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_fsync_parallel.py --directory /tmp --samples 1000000 --workers 8` | 1,000,000 samples, 1,068.93 s; P50 9,180.429 μs, P99 22,383.176 μs, P99.99 101,133.852 μs | NOT_MET | NEEDS_PROD | Eight writers overwrite one byte before each file fsync; /tmp ext4, concurrent local test and fsync load, no CPU isolation. Subsequent single-writer pilot (`UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_fsync.py --directory /tmp --samples 10000`) gave P50 4,107.301 μs, P99 8,382.577 μs, P99.99 55,202.100 μs; it is below 1M samples. Neither run establishes the hardware limit or justifies relaxation. |
| DB 故障緩衝能力 | 30 天 | `df -h /tmp` | 770 GiB available at measurement; no representative ingest rate or 30-day outage test | NOT_MET | NEEDS_PROD | Capacity depends on rate, reserve, retention, and deployed filesystem. |
| Replay 速率／正常寫入速率 | ≥20× | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_batch_probe.py --directory /tmp --rows 100000` | Local replay / batch WAL write ≈0.445× | NOT_MET | NEEDS_PROD | Neither measurement includes full production services; not a production ratio. |
| 靜默資料毀損 | 0 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync pytest --no-cov -q -n 2 tests/unit/test_unit09_dlq_marker_corruption.py tests/unit/test_unit09_missing_batch_header.py tests/unit/test_unit09_corrupt_replay.py` | 39 tests passed, including missing batch headers, invalid table names and damaged DLQ metadata markers; global corruption not measured | NOT_MET | NOT_MET | Malformed batch headers are quarantined and damaged DLQ markers refuse replay. New batch and emergency files carry versioned integrity digests; an emergency row corruption regression failed before the fix. Legacy files, missing files, and removal of all integrity metadata remain unprotected. |
| 已承諾持久化事件 RPO | 0 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_crash_probe.py --directory /tmp --cases 1000` | 1,000 process-crash cases, 333 replayed rows, 0 mismatches | NOT_MET | NOT_MET | Not power-loss testing; WAL-first add may acknowledge in-memory buffering before fsync. A failed or first directory fsync is no longer incorrectly throttled (13 focused tests in the data-loss row); coalesced syncs remain outstanding until completed and fsync may be disabled. |
| Crash Recovery Tests | 10^7 | `UV_CACHE_DIR=/tmp/unit09-uv-cache UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit09_crash_probe.py --directory /tmp --cases 1000` | 1,000 abrupt exits, 333 published files replayed, 0 failures in 21.699 s (2026-12-14) | NOT_MET | NEEDS_PROD | Only 0.01% of the required count. Synthetic orders with a local insertion stub. No power loss or ClickHouse failure. |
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
separate ClickHouse dedup marker is not an atomic exactly-once protocol.
New DLQ files include a digest of table, row count, and serialized rows, and
their table must agree with the filename. Legacy DLQ files lack that digest.
Cancelled asynchronous batch flushes now wait for the executor write to
finish before propagating cancellation, even if cancellation is repeated. A
failed write is merged back for retry; a successful write is not requeued.
Consequently shutdown can wait indefinitely for a stuck filesystem write;
this change does not make in-memory WAL-first admission durable or solve
partial multi-file writes.

On an insert failure the loader keeps the original WAL for retry rather than
also creating a replayable DLQ copy. Existing DLQ files still need manual
reconciliation. WAL and DLQ archiving refuse a same-name destination and retain
the source; a failed archive directory fsync can leave both copies and similarly
requires reconciliation. These safeguards do not make ClickHouse insertion
and the dedup marker atomic.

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
