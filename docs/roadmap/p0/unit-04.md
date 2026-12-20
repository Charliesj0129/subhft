# P0 unit 04 — Execution Router / Fill Processing

Kernel/local and production statuses are independent. All measurements use
synthetic data and no broker, production or network access. A finite test does
not establish an unconditional zero-loss, 100% or exactly-once guarantee. The
production status refers to whether the existing Python service path satisfies
the target; none of the offline kernels is wired into a service.

Owner decision C reclassification: all 12 specification rows were reviewed
independently for each column. Measurements below identify their exact commands
and scope; they are not evidence of a deployed service. The four bounded
synthetic workloads that execute their stated local targets are MET / NEEDS_PROD.

On 2026-12-13, `.venv/bin/python scripts/roadmap/unit04_normalize_shadow.py --samples 1000000`
found zero mismatches in price, quantity, side and match timestamp across
1,000,000 calls alternating two synthetic callbacks. With CI running on the
same host, P99 was 3.493 μs for the integer kernel called from Python and
56.016 μs for full Python normalization. Both exceeded the 1 μs target.
The decoded-field normalization kernel
does not cover the whole callback and remains NOT_MET / NOT_MET; the Python
path was also measured above its target. The seven zero-loss, identity and
recovery rows remain NOT_MET / NOT_MET: focused cases cannot establish their
unqualified targets, and known failure windows remain. No broker, production or
network evidence was assumed.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
| --- | --- | --- | --- | --- | --- | --- |
| 成交永久遺失 | 0 | `.venv/bin/python -m pytest -p scripts.required_tests --no-cov -q tests/integration/test_execution_restart_recovery.py tests/integration/test_gateway_multi_runner.py tests/integration/test_order_risk_halt_pipeline.py tests/integration/test_risk_order_execution_pipeline.py` | 18 integration cases with synthetic input and broker doubles. The order-to-fill path now checks the strategy position before and after replay. | NOT_MET | NOT_MET | Shutdown reports undrained callbacks; position application and checkpoint persistence are not atomic. |
| 重複成交入帳 | 0 | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run pytest -q --no-cov tests/unit/test_roadmap_unit04_timestamp_identity.py` | 10 passed; focused identity and migration cases | NOT_MET | NOT_MET | Integer-nanosecond rounding was fixed, with v4 keys and conservative old-key guards. Bounded dedup, ambiguous broker identities and non-atomic position/checkpoint recovery remain. |
| Fill Identity 正確率 | 100% | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run pytest -q --no-cov tests/unit/test_roadmap_unit04_overflow.py tests/unit/test_roadmap_unit04_dlq_corrupt_recovery.py tests/unit/test_roadmap_unit04_synthetic_identity.py` | 12 passed; focused cases only | NOT_MET | NOT_MET | Synthetic ID and event now share the same timestamp; missing timestamps still cannot establish stable replay identity. Integer microseconds can round by tens of nanoseconds; changing that requires safe v4 replay migration. Indistinguishable deals can collide. |
| Callback Normalization P99 | ≤1 μs | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_normalize_nogil.py --samples 1000000`; `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_normalize_shadow.py --samples 1000000` | 2026-12-14, one million per run with zero field mismatches. P50/P99/P99.99 in μs for decoded nogil 0.040/0.044/0.248, kernel call 1.321/11.017/12133.068, full Python 30.404/281.019/28141.814 | NOT_MET | NOT_MET | The measured kernel covers only pre-decoded price, quantity, side and integer-nanosecond timestamp; excludes parsing, IDs, account/strategy resolution, fees and event construction. Its Python-call P99 also missed the target. |
| Fill-to-Position Update P99 | ≤2 μs | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_position_benchmark.py --samples 1000000` | 1,000,000 samples; 0 Python-oracle mismatches; kernel P50/P99/P99.99 0.446/0.773/25.175 μs | MET | NEEDS_PROD | Bounded integer `Position.update` kernel, including Python-to-Numba calls; excludes account lookup, aggregates, async hop, router and persistence. Inputs outside its domain are rejected; no live wiring. |
| 模擬 Execution Event 吞吐量 | ≥1M/s | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_throughput.py --count 1000000` | 1,000,000 callbacks; 36,038,242/s; 0 per-event Python-oracle mismatches | MET | NEEDS_PROD | Numba integer-identity FIFO dedup and bounded position math; includes state trace, excludes callback parsing, account lookup, delivery and persistence. |
| 重複 Callback 注入測試 | 10^9 | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_count_sim.py --mode duplicates --count 1000000000` | 1,000,000,000 callbacks; 500,000,000 accepted and 500,000,000 duplicates; 0 per-decision oracle mismatches; 39.196 s | MET | NEEDS_PROD | Numba FIFO model, capacity 10,000; blocks of 10,000 identities followed by reversed redeliveries. Independent arithmetic decision and aggregate oracles; no strings, real router, crash or broker. |
| Out-of-order Callback 測試 | 10^8 | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_count_sim.py --mode out-of-order --count 100000000` | 100,000,000 callbacks; 99,218,750 descending transitions; 0 per-decision oracle mismatches; 4.121 s | MET | NEEDS_PROD | Numba FIFO model reverses source timestamps in groups of 128; independent arithmetic decisions and aggregate checks. No real router, position accounting or broker. |
| 可解析孤兒成交最終解析率 | 100% | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_sandbox_pytest.py -q --no-cov tests/unit/test_roadmap_unit04_timestamp_identity.py tests/unit/test_fill_gap_recovery.py tests/integration/test_execution_restart_recovery.py` | 16 passed, including focused gap recovery cases | NOT_MET | NOT_MET | Bounded retry batches rotate the in-memory queue and new mappings trigger retry; overflow is preserved for recovery rather than automatically retried. |
| 無法歸屬成交偵測率 | 100% | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run pytest -q --no-cov tests/unit/test_roadmap_unit04_retry_safety.py tests/unit/test_roadmap_unit04_regressions.py tests/unit/test_fill_dlq.py tests/unit/test_execution_router_orphan_persists.py` | 52 passed; focused cases only | NOT_MET | NOT_MET | Tested callback shapes are not exhaustive; unresolved fills remain in the DLQ and checkpoint-only ownership guesses are disabled. |
| DLQ 永久遺失 | 0 | `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_sandbox_pytest.py -q --no-cov tests/unit/test_roadmap_unit04_sidecar_restart.py tests/unit/test_roadmap_unit04_short_writes.py tests/unit/test_roadmap_unit04_dlq_corrupt_recovery.py tests/unit/test_fill_dlq.py` | 50 passed; focused cases only | NOT_MET | NOT_MET | An unreadable main file blocks snapshots; snapshot and sidecar short writes are failures. After restart a separator protects a new sidecar record from an incomplete old tail. Sidecar writes on overflow are not fsynced. Normal add is not durably committed before crash; the failure latch is in-memory; position updates and checkpoint are not atomic. |
| 已持久化成交 Crash Recovery | 100% | `UV_OFFLINE=1 uv run --no-sync python scripts/roadmap/unit04_crash_recovery.py --cases 1000` | 1,000 abrupt exits after successful DLQ persistence, 2,000/2,000 fills recovered, 1,000 held, 0 mismatches | NOT_MET | NOT_MET | DLQ only. The deduplication window and position checkpoint are separate writes. No crash proof across these writes. |

The large-count checks execute the full stated synthetic workloads and compare
each acceptance decision with an independent arithmetic oracle, plus aggregate
checks. Their times do not measure execution-service throughput or latency.

The v4 dedup key preserves distinct integer-nanosecond timestamps. On migration,
retained v3 and v2 keys are checked against both exact and historically rounded
forms, including generated fill IDs. This deliberately remains conservative:
old rounded keys can suppress another indistinguishable fill until eviction, and
v2 keys cannot disambiguate accounts.

The sandbox used here denies `socketpair().send()` with `PermissionError`, so
ordinary asyncio executor tests can time out waiting for loop wakeup. The local
pytest wrapper polls the selector to let callbacks run; it changes scheduling
and is never used for latency measurements. The unwrapped restart test timed out
at teardown; the standalone `asyncio.to_thread` reproduction also hung.

The previous dedup-decision shadow was rerun with 100,000 callbacks and zero
mismatches. `UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python scripts/roadmap/unit04_shadow.py --count 100000`
reported kernel-call P50/P99/P99.99 0.420/0.534/23.177 μs and Python dedup
0.798/1.410/43.784 μs. This excludes callback normalization, position updates,
persistence and a wired live path.

Retry batching bounds resolver calls per pass, but removal from the in-memory
overflow list can still cost O(backlog); no worst-case event-loop bound was measured.

The overflow, malformed-DLQ and missing-timestamp identity regressions were
observed failing before their respective fixes. Retained malformed rows still
require operator recovery. A failed DLQ read blocks main-file snapshots; pending fills are sent to a
separate durable sidecar for manual recovery when sidecar persistence succeeds. Integer microseconds
`1700000000000001` currently normalize to `1700000000000001024` ns rather
than `1700000000000001000` ns. A direct precision change can make existing v4
keys miss a replay and requires a migration that also avoids suppressing a
distinct fill. The note in the identity row about microsecond rounding refers
to that unresolved issue; the v4 migration above addresses nanoseconds only.

The overflow append regressions for a failed read, an unparsed partial record,
a valid record without its final newline, a partially failed write and a short
write each failed before their respective guards. Overflow quarantine is
flush-only; durability requires a later successful `persist()` and operator
inspection of the sidecar.

Unknown or absent fill direction is rejected instead of being treated as BUY;
the normal and shutdown paths send a normalization failure to WAL fallback.
False, cancelled and synchronously failed WAL writes increment the failure
metric. Shutdown drains its queue first and waits for WAL tasks it starts during
that drain within the remaining monotonic deadline; it logs unconfirmed writes
on timeout. Fallback tasks started before the drain now share that bounded wait.
These safeguards do not guarantee durability: fallback remains asynchronous and
can be unavailable or fail. A task started by an
in-flight router operation after the shutdown snapshot can still be missed.

Shutdown now transfers overflow callbacks behind already queued callbacks,
one per iteration, while its drain deadline permits. It reports queued and
overflow counts if that deadline leaves work behind. Both empty-queue and
full-queue regressions failed before the change, as did the deadline-reporting
regression. Events arriving after the final check and callbacks remaining at
the deadline are not made durable by this change.

Snapshot and sidecar writes now reject short writes. A failed snapshot does not
replace the old DLQ file; sidecar failures remain eligible for retry. A later
same-process sidecar retry separates the partial tail with a newline. The
sidecar is manual-recovery data. The first append by a new DLQ instance inserts
a newline when a sidecar already contains data, so even a crash-truncated tail
cannot merge into the next record; an already complete tail gains a blank line.
The restart regression failed before the separator fix. The loader now opens
the main file directly and treats only `FileNotFoundError` on open as absence;
other read failures prevent a later snapshot from replacing unread contents.
The regression simulating a masked existence check and a denied open failed
before this change. Six nonfinite timestamp/quantity cases reject the fill and
request the normal WAL fallback. WAL JSON encodes NaN and infinities as null,
so it does not retain the exact invalid numeric value; that fallback also does
not establish successful persistence or automatic replay.

Reproduce the microsecond precision result with
`UV_CACHE_DIR=/tmp/roadmap-u04-uv UV_NO_SYNC=1 uv run python -c 'from hft_platform.execution.normalizer import ExecutionNormalizer; print(ExecutionNormalizer()._normalize_ts_ns(1700000000000001))'`.

## Execution boundaries

Order and fill quantities use the same unsigned whole-lot parser bounded by
signed 64-bit storage. Fill quantities must be positive. Restored retry rows
also pass fill validation. Invalid records remain available for reconciliation
and cannot enter the retry queue.

The harness checks that collector failures cannot interrupt normal routing,
position application or WAL fallback. Each protected scope permits one
synchronous metric write. During startup gap recovery a reporting failure
after an uncertain application still propagates and the remaining tail is
requeued. Local fault injection does not establish the permanent loss,
deduplication or recovery targets across broker sessions.

## Local recovery and latency reruns on 2026-12-14

The fill recovery probe uses a private temporary directory and a new process
per snapshot. Each writer persists an ordinary orphan and a fill held for
reconciliation, then calls `os._exit` without normal shutdown. A new reader
checks every event field, drains only the ordinary fill, verifies that a
second drain is empty and checks the held event and marker. Successive
snapshots use different IDs and quantities to detect stale reads. This does
not exercise a broker, position replay or a crash during persistence.

Both normalization runs shared the host with concurrent checks. The nogil
measurement starts after decoding. The full Python callback P99 missed 1 μs.
