# P0 unit 02 — Contracts / Events

Targets are from [metrics-spec-t3.md §02](../metrics-spec-t3.md). MET is
reserved for the complete stated target, not the subset covered by a test.
All commands below were run with `UV_CACHE_DIR=/tmp/uv-cache UV_NO_SYNC=1
UV_OFFLINE=1` exported; pytest uses no more than two workers. The compiled
codec measures an already allocated, aligned, fixed-width packed ring row on
little-endian hardware, not the complete event ABI or service path. The fuzz
count covers a declared numeric packed-event subset, not every event schema.
No production deployment or live shadow run has been performed.
Offline tick comparison: `uv run python scripts/roadmap/unit02_shadow.py
--samples 10000` returned 10,000 samples and zero mismatches. This small run
is a parity diagnostic, not the required million-sample latency measurement.

On 2026-12-13, `.venv/bin/python scripts/roadmap/unit02_shadow.py --samples 1000000`
found zero mismatches in 1,000,000 synthetic ticks. Shared-host P99 during CI
was 30,161 ns for Python normalization, 14,577 ns for packed ingestion,
1,368 ns for validation and 2,001 ns for the codec round trip. Only fields
common to both paths were compared, with a single mapped symbol and frozen
clock. These timings include Python overhead.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---|---|---|---|---|---|
| Schema Contract Test 通過率 | 100% | `uv run pytest --no-cov -q -n 2 tests/unit/test_contracts.py tests/unit/test_events_contract_ref.py tests/unit/test_event_immutability.py` | 51 passed | NOT_MET | NOT_MET | Existing selected tests are not a complete schema inventory. |
| 序列化／反序列化正確率 | 100% | `uv run python scripts/roadmap/unit02_kernel_codec_bench.py --samples 1000000` | 1,000,000 varied packed rows compared byte-by-byte with independent shift-based oracle; 0 mismatches | NOT_MET | NOT_MET | Packed rows only; does not cover all Python event types or their serialization formats. |
| 價格及數量精度錯誤 | 0 | `uv run pytest --no-cov -q -n 2 tests/unit/test_unit02_codec.py tests/unit/test_unit02_event_validation.py tests/unit/test_unit02_schema.py tests/unit/test_normalizer.py tests/unit/test_normalizer_coverage.py tests/unit/test_normalizer_deep.py tests/unit/test_normalizer_negative_price.py tests/unit/test_normalizer_timestamp.py tests/unit/test_market_data_normalizer_behavior.py tests/unit/test_normalizer_error_paths.py tests/unit/test_md_normalize_helpers.py tests/unit/hotpath` | 570 passed | NOT_MET | NOT_MET | Partial coverage; int64 overflow rejected on tick, book, snapshot and packed ingest; 10 failures before fixes. Other producers and precision cases remain. |
| 不合法事件流入下游 | 0 | `uv run pytest --no-cov -q -n 2 tests/unit/test_unit02_event_validation.py tests/unit/test_unit02_timestamp_preservation.py` | 100 passed, 9 xfailed; incomplete coverage | NOT_MET | NOT_MET | Normalizer and packed ingest reject negative, above-int64 and non-finite source timestamps, including huge integers and negative subnanosecond values that previously became zero; 35 added cases failed before the fix. Arbitrary event constructors and other producers remain unguarded. |
| Schema Fuzz Testing 累計案例 | 10^9 | `uv run python scripts/roadmap/unit02_fuzz.py --cases 1000000000` | 1,000,000,000 cases; 0 mismatches; 25.587 s | MET | NEEDS_PROD | Numeric packed-event subset; construction-label oracle; 1 valid and 11 mutation classes, not a comprehensive schema inventory. |
| Event Encoding P99 | ≤100 ns | `uv run python scripts/roadmap/unit02_kernel_codec_bench.py --samples 1000000` | 1,000,000; P50 24 ns, P99 31 ns, P99.99 90 ns | MET | NEEDS_PROD | Numba fixed 256-byte row; clock sampling overhead included; kernel is not wired into service. |
| Event Decoding P99 | ≤100 ns | `uv run python scripts/roadmap/unit02_kernel_codec_bench.py --samples 1000000` | 1,000,000; P50 24 ns, P99 32 ns, P99.99 88 ns | MET | NEEDS_PROD | Same fixed-row scope; independent byte oracles; not a live-service decoder. |
| 相容版本契約驗證率 | 100% | — | Not measured | NOT_MET | NOT_MET | No complete version compatibility inventory or oracle. |
| 熱路徑資料拷貝次數 | 0 | — | Not measured | NOT_MET | NOT_MET | Normalizer builds arrays and packed ingest writes a ring row; full path requires copy accounting. |
| 事件時間戳語義一致性 | 100% | `uv run pytest --no-cov -q -n 2 tests/unit/test_unit02_event_validation.py tests/unit/test_unit02_timestamp_preservation.py` | 100 passed, 9 xfailed | NOT_MET | NOT_MET | Future correction and lag clamp overwrite source or local timestamps. A direct change broke seven packed-path parity tests and may poison LOB ordering or defeat strategy staleness checks; safe raw timestamp preservation requires coordinated downstream and packed-path migration. |
