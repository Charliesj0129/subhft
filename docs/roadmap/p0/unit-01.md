# P0 Unit 01 — Observability / Metrics

Source: [T3 specification, section 01](../metrics-spec-t3.md). Each of its 12
metrics is reclassified independently for the local and production columns.
`NOT_MET` includes incomplete coverage or a known defect; `NEEDS_PROD` means
deployment, real workloads, collection or actual configuration remain
unverified. A static count or a narrow regression is not an independent oracle
for a complete 100% population. No target has been relaxed.

Commands use the existing local environment with an offline writable uv cache.
`--no-cov` avoids treating a deliberately focused test run as the full-suite
coverage gate. Local findings date to 2026-12-01 except the trace rerun on 2026-12-13.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---|---|---|---|---|---|
| 關鍵業務 Metric 覆蓋率 | 100% | `make critical-metrics-check STRICT=1 DRIVE=1` | 2026-12-19 inventory: 88 failure modes, 190 critical metrics, 0 violations. 39 metrics were proven by a real-path driver when the inventory was first built; POS-05 and POS-06 have no metric. | NOT_MET | NEEDS_PROD | `config/monitoring/critical_metrics.yaml`. Most metrics still lack a test that drives the real writer, and about 60 have no alert, rule, dashboard or runbook reading them. |
| Metric 實際採集成功率 | ≥99.9999% | `UV_CACHE_DIR=/tmp/uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit01_scrape_probe.py --samples 1000` | 1,000/1,000 WSGI scrapes contained all 470 initially present series; P50 2.767 ms, P99 5.936 ms, P99.99 13.497 ms; projected 1M incl. oracle 9,703 s | NOT_MET | NEEDS_PROD | Registry series inventory is an independent output-format oracle, not an independent inventory of required business metrics. Short run, no HTTP, scrape scheduling, workload-generated labels, failures or deployment. Full 1M projected beyond 45 min. |
| 關鍵事件 Trace 完整率 | 100% | `.venv/bin/python scripts/roadmap/unit01_causal_probe.py` | 1,200 of 1,200 expected critical records, zero duplicates or drops. Overload and a writer outage: 6,000 of 6,000 recorded each. Full lane and storage broken until exit: records lost, every loss counted | NOT_MET | NOT_MET | Synthetic population. A full lane, storage that fails until exit, and a crash can still lose records. The next start reports a crash, but the number lost is unknown. No fsync. Tracing is off by default. |
| 非關鍵事件 Trace 完整率 | ≥99.999% | `.venv/bin/python scripts/roadmap/unit01_trace_probe.py` | 100,000 synthetic IDs across three stages. All 300,000 records persisted with zero missing, extra, dropped or failed writes. | NOT_MET | NOT_MET | Flush every 1,000 IDs. Ordinary records are still dropped, and counted, when their ring is full or the producer lock is busy. Sustained production traffic and the full stage population remain unmeasured. |
| Critical 故障偵測 P99 | ≤100 ms | `.venv/bin/python scripts/roadmap/unit01_fault_detection.py --samples 100000 --workers 8` | Not measured on an idle machine. Smoke run on a shared host, 40 samples per fault: none missed, highest bounded P99 83 ms | NOT_MET | NEEDS_PROD | In-process detection only; scrape and notification delay come on top. A stall that holds the GIL is seen only when it ends (smoke P99 128 ms) and is reported without a bound. Feed silence is timed from its threshold. |
| 告警誤報率 | ≤0.01% | `UV_CACHE_DIR=/tmp/uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit01_rule_inventory.py` | 32/122 alerts named in loaded test files; no false-positive rate | NOT_MET | NEEDS_PROD | Named tests are an upper bound on coverage, not a false-positive oracle. |
| 關鍵告警漏報 | 0 | `UV_CACHE_DIR=/tmp/uv-cache UV_NO_SYNC=1 uv run pytest --no-cov -q -n 2 tests/unit/test_unit01_attribute_error_scrape.py tests/unit/test_unit01_partial_scrape.py tests/unit/test_unit01_partial_scrape_alert.py tests/unit/test_metrics_server.py tests/unit/test_prometheus_rule_files_loaded.py tests/unit/test_unit01_wal_alert.py tests/unit/test_unit01_wal_corruption_metric.py` | 17 tests passed across seven files; no complete fault population | NOT_MET | NOT_MET | Partial scrape is signalled for TypeError and AttributeError, including unnamed collectors; WAL counter alert no longer needs a baseline. Counter resets on loader restart, failed quarantine is not counted, and complete fault coverage is unproven. Rule execution needs promtool and deployment. |
| Metric 記錄效能額外負擔 | ≤0.1% | `UV_CACHE_DIR=/tmp/uv-cache UV_NO_SYNC=1 uv run python scripts/roadmap/unit01_metric_cost.py --samples 1000000` | 1M paired samples: baseline P50/P99/P99.99 1,901/2,898/104,034 ns; with counter 2,231/4,314/147,171 ns; mean overhead 18.390% | NOT_MET | NEEDS_PROD | Five-level synthetic `_scale_book_levels` plus one actual `feed_events_total` counter increment, paired in alternating order; not the complete pipeline or all metric operations. No CPU isolation; timer overhead included. Counter delta 1M. |
| 跨模組因果關係追蹤率 | 100% | `.venv/bin/python scripts/roadmap/unit01_causal_probe.py` | 100 of 100 synthetic IDs span all nine stages. Source scan: every literal order-path stage is declared critical | NOT_MET | NOT_MET | Direct emitter calls with generated IDs. Five declared stages have no emitter: `fill`, `order_command`, `order_intent`, `risk_check`, `risk_decision`. The scan found no trace for broker order-status callbacks. No production evidence. |
| 歷史事故自動重建率 | 100% | `.venv/bin/python scripts/roadmap/incident_replay.py report` | 2026-12-18: 8 of 65 recorded incidents (12.3%) reconstructed; 5.4% when 82 unreviewed fix commits count. Two more replays use an inferred input and are not counted. | NOT_MET | NEEDS_PROD | `docs/incidents/incident_inventory.yaml`. 29 records have no scenario yet; 5 have lost their evidence and 2 concern removed code, and both stay in the denominator. |
| 監控規則測試覆蓋率 | 100% | `.venv/bin/python scripts/roadmap/unit01_rule_inventory.py` | 2026-12-19: 131/131 alerts have a firing and a quiet case, 14/14 recording rules have an expression test, no known unfireable rule. | MET | NEEDS_PROD | `make alert-rules-test` passes on the Prometheus version compose deploys (v3.17.0). The host loads an older rule set until these files are deployed. |
| 無生產者或無採集來源的關鍵 Metric | 0 | `.venv/bin/python scripts/dead_metrics_scan.py --output-dir /tmp/unit01-dead-current` | 2026-12-19: 320 defined, 320 with a traced writer, 0 unreferenced, 44 referenced only dynamically, 0 alerts on an unreferenced metric. | NOT_MET | NEEDS_PROD | Six metrics without a producer were removed. A traced writer is static evidence; it does not prove that the writer runs or that the series is scraped. |

The full critical metric/event/incident populations and ground-truth oracles are
still needed. In particular, no production or kernel row is marked MET on the
strength of a narrow unit test or a static scan.

The current alert improvements cover specific failure modes, not all
critical alerts. The partial-scrape rule now uses a one-minute range intended
to retain samples for evaluation after recovery; the new transient-recovery
promtool test is written but not run. A WAL quarantine counter is process-local; restart can
erase the signal before it is scraped. Making this durable needs coordination
with unit 09 and a recovery/acknowledgement policy. Promtool execution is
required before the new rule cases can be treated as behavioral evidence.

The diagnostic sampler defaults to disabled. When enabled, it hands critical
events and unsampled ordinary events to a bounded worker.
`make harness-check` exercises typed and object dispatch with a broker double,
fill recovery, blocked storage, overflow and missing or duplicated stages.

On 2026-12-13, `.venv/bin/python scripts/roadmap/unit01_trace_latency.py --samples 10000`
measured six producer calls together at P50 5,055 ns and P99 21,604 ns.
All 60,000 records drained. This excludes drain latency and uses a short
shared-host workload with regular flushes.

## Trace writer follow-up

Tracing stays disabled by default. Once enabled, an absent sampling interval
now selects every event. Explicit sampling still applies to noncritical stages.
An invalid interval retains the previous fallback of 100. This increases
potential disk traffic for previously sampled deployments. Critical records have
their own bounded lane and are retried after a storage error. The ordinary ring
can still drop records during contention or overload.

The probe compares counts by stage and ID across all written files. An extra
copy cannot offset a lost ID. The harness injects exceptions into drop and
error counters and checks that the next accepted record reaches disk. Failed
writes still cause an incomplete drain result.
