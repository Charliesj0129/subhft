# P0 Unit 10 — CI / Deployment / Security

Targets are from [metrics-spec-t3.md](../metrics-spec-t3.md), section 10.
A passing component test is not evidence that a whole-system target is met.
`NOT_MET` means local work or evidence remains possible; `NEEDS_GITHUB` and
`NEEDS_PROD` identify acceptance evidence requiring those environments. A
component test does not satisfy an environment-wide zero-defect target. The 2026-12-14 timing sample uses read-only GitHub metadata. No
workflow or production operation was started. Commands below are the exact
local commands run; a dash means no local measurement was possible or made.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
|---|---|---|---|---|---|---|
| 全域 Test Coverage | ≥98% | `uv run --no-sync python scripts/roadmap/unit10_coverage_check.py coverage.xml` | 2026-12-25 on `integrate/p0-20261225`: 69,279/70,112 lines and 22,141/22,586 branches, 98.62% combined. | MET | NOT_MET | The report comes from a full `make ci`. 29,973 passed, 2 failed, 18 skipped, 15 xfailed; both failures (a 30 s limit under load and a socket path longer than the system allows) are corrected and pass on their own. The numba kernels count because the tests run them a second time with the JIT disabled and compare with the compiled result. No line was excluded or removed to raise the figure. The branch is local; no hosted run exists. |
| 資金安全關鍵 Branch Coverage | 100% | `uv run --no-sync python scripts/roadmap/unit10_branch_check.py coverage.xml` | 2026-12-25 covered 5,290/5,290 branches (100%) | MET | NEEDS_GITHUB | Execution 1,344/1,344, gateway 532/532, order 1,644/1,644, risk 1,770/1,770, from the full local run of `integrate/p0-20261225`. Requires a full CI report from the same revision for hosted verification. |
| Mutation Testing Score | ≥98% | `.venv/bin/python scripts/roadmap/unit10_safety_mutants.py --jobs 6` | 2026-12-25: 20 safety-critical targets, 2,993 mutants, 112 equivalent; 2,879 of 2,881 killable ones killed (99.93%) | NOT_MET | NOT_MET | The inventory names its functions in `scripts/roadmap/unit10_safety_mutants.toml` and lists what it leaves out, so this is not a whole-project score. The figure joins one full run with reruns of the survivors after tests were added; no single full run at one revision exists yet. |
| 安全關鍵可殺死 Mutants 通過率 | 100% | `.venv/bin/python scripts/roadmap/unit10_safety_mutants.py --jobs 6` | 2026-12-25: 2,879 of 2,881 killable mutants killed; 0 survived, 2 timed out | NOT_MET | NOT_MET | A timeout is not counted as a kill; both are endless loops. Admission ledger, loss exit, halt flattener and dispatch body are outside the inventory. Equivalent mutants are recorded in `scripts/roadmap/unit10_safety_mutants_classified.toml`. |
| Flaky Test Rate | ≤0.001% | Historical integration subset; CI changes are deferred | 20/20 historical runs passed; not revalidated in this branch. | NOT_MET | NEEDS_GITHUB | The subset does not measure the global rate. |
| 效能 Regression 容忍度 | ≤1% | `uv run --no-sync python scripts/roadmap/unit10_paired_gate.py report --data /home/charlie/.cache/unit10_paired/campaign_20261225 /home/charlie/.cache/unit10_paired/campaign_20261225a /home/charlie/.cache/unit10_paired/campaign_20261225b /home/charlie/.cache/unit10_paired/campaign_20261225c --group 8` | 2026-12-25 NOT reached. 46 benchmarks, identical code on both sides, 20 independent comparisons each: the gate (fail unless the whole 95% interval is within +1%) failed 714 of 920 times. It failed 873/920 with 1% injected, 912/920 with 2% and 920/920 with 5%. At zero observed false alarms the smallest detectable slowdown is 1.25% to 6.11% by benchmark (median 2.89%). | NOT_MET | NEEDS_GITHUB | Paired alternating blocks on one pinned virtual CPU; per-benchmark figures and scope are in the section "Paired performance gate measured on 2026-12-25". The false alarms come from interval half widths above 1%. No committed baseline was changed. |
| PR 關鍵測試回饋 P95 | ≤2 min | `.venv/bin/python scripts/critical_tests.py check` | Five sharded critical-test jobs are defined. One cold shard took 87 to 121 s locally with two workers; hosted P95 is not measured. | NOT_MET | NEEDS_GITHUB | Earlier hosted proxy: full test job P95 1,123 s across 17 runs. Measure with `scripts/ci_feedback_p95.py` after about 20 hosted runs. 16 slow files are deferred to the full suite with a reason each. |
| Build Artifact Provenance | 100% | `uv run pytest --no-cov -q tests/unit/test_deploy_workflow_contract.py` | The publish workflow attests and verifies each image digest; its contract tests pass. No image has been published through it. | NEEDS_GITHUB | NEEDS_GITHUB | Verify all published artifacts and attestations after a real run. An attestation failure leaves a scanned but unattested tag in the registry. |
| Reproducible Build | 100% | `make verify-reproducible-build` | 2026-12-18: two independent no-cache builds of `d8ec675d2` gave the same image ID; the previous Dockerfile gave two different IDs. | NEEDS_GITHUB | NEEDS_PROD | One image on one host. Builds on another day, on a hosted runner and the deployed digest are unverified. |
| 未授權生產部署 | 0 | `make deploy-host-drift-check` | The guard compares host files, images and the deploy ledger. A 2026-12-17 read-only run reported 32 changes without a ledger row; most are files dated July to October. | NEEDS_GITHUB | NEEDS_PROD | The SSH deploy path is removed from the workflow on this branch. The owner has not approved a baseline, and the check is not scheduled. |
| 生產環境失控設定漂移 | 0 | `make deploy-host-drift-check` | 2026-12-17 read-only run against `27df2e6cc`: 212 uncontrolled and 3 proposed-approved differences. | NOT_MET | NEEDS_PROD | Needs an owner-approved baseline, remediation and continuous evidence. |
| 未處理 Critical 漏洞 | 0 | `uv run python scripts/scan_images.py` | 2026-12-18 Trivy: the upgraded service images have 0 Critical. The platform image has 2, CVE-2025-7458 and CVE-2023-45853, without a Debian fix. | NOT_MET | NEEDS_PROD | Python production dependencies had no Critical finding on 2026-12-17. The host still runs the older images until a deployment. |
| 標準部署回滾時間 | ≤10 s | `make deploy-host-drift-check` | 26 ledger restarts took at least 60 s; median 73.5 s, maximum 102 s. | NOT_MET | NEEDS_PROD | The 60 s broker-session wait rules out 10 s with one process. `docs/runbooks/deploy-drift-guard.md` proposes separating the broker session from the strategy process. |

The deployment workflow, image and scan changes are on a local branch and have not run on GitHub.

The 1% gate compares all named benchmark medians directly and rejects missing,
duplicate, invalid, or mismatched evidence. Shared runners can cause false
failures; that is not evidence for changing the target. The committed baseline
is not compatible with the tested suite. CI integration is deferred.

The two local samples were produced sequentially by:
`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline pytest tests/benchmark --no-cov --benchmark-only --benchmark-json=/tmp/codex-u10-benchmark-a.json -q -n 0 > /tmp/codex-u10-benchmark-a.log 2>&1 && UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline pytest tests/benchmark --no-cov --benchmark-only --benchmark-json=/tmp/codex-u10-benchmark-b.json -q -n 0 > /tmp/codex-u10-benchmark-b.log 2>&1 && UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_performance_gate.py --baseline /tmp/codex-u10-benchmark-a.json --current /tmp/codex-u10-benchmark-b.json`.
Both runs had 3 passed and 7 skipped. The three benchmark round counts were
16,930/7,334, 94,403/89,215, and 10,724/1,916; the third median changed
-1.151%. These runs lack P99/P99.99 and the required million samples, so they
are diagnostic only and cannot meet a latency target.

The boundary probe flips only equality at each `<`, `<=`, `>` or `>=`
comparison in the selected `check` methods. Added tests exercise exact
notional, position, loss, price-band and expiry-window boundaries. The six
previously surviving mutations were killed in the full rerun. The probe's
own equality-only test was also checked against an intentionally wrong
operator in an isolated temporary copy; that copy produced `1 failed, 3
passed` and its test file was removed.

The arithmetic probe replaces `+` with `-`, `-` with `+`, and `*` with `+`
in the same six `check` methods. It distinguishes nested expressions using
their full source spans, tests the unmodified suite first, and runs each
mutant in a fresh process. Its 15/15 result is a bounded diagnostic, not a
claim about other operators, methods, or safety domains. Its nested-product
test passed and was also run against an intentionally incorrect operator in
an isolated temporary copy, where it failed as expected.

Diagnostic rerun:
`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline pytest tests/unit -x -v -n 2 --dist worksteal --no-cov --timeout=30 -p no:hypothesis -p no:faulthandler`
ended with `1 failed, 1219 passed, 3 skipped, 1 error in 56.32s`. The failures
were a crashed worker in `test_load_config_truncates_when_over_per_client_limit`
and a 30-second async teardown timeout in `test_warn_at_threshold`. Their root
causes were not established at the time; neither is evidence about coverage.

The Shioaji test was subsequently reproduced in isolation with exit 139 and
`PYTHONFAULTHANDLER=1`, at the native SDK constructor in
`src/hft_platform/feed_adapter/shioaji/client.py:316`. Its four config tests
now replace the SDK handle with a scoped mock; all four pass without invoking
the broker. Separately, the margin test assertion passes, but standard teardown
times out: even a standalone `asyncio.run(asyncio.to_thread(...))` hangs in
this sandbox, and a Unix `socketpair().send(...)` raises `PermissionError`.
As a diagnostic only, a temporary pytest plugin substituted an OS pipe for
the asyncio wakeup socket; the margin test then completed with 1 passed. This
does not validate the ordinary socket-based event loop.

The subsequent diagnostic unit-suite attempt stopped after ten worker crashes
at 41%: three subscription-config cases, five real-SDK order typing cases,
one contract-refresh case, and one client-mode case. The report explicitly
states failed workers did not return coverage data. An isolated real-SDK order
typing case also exits 139 at `sj.Shioaji(simulation=True)`; its actual SDK
conversion checks cannot be replaced with a mock without weakening them. The
temporary `/tmp/codex_u10_pipe_plugin.py` changes only the event loop's wakeup
transport to an OS pipe for diagnosis; it is not a repository artifact.

The later broad risk/gateway/position subset exited 0 and wrote its coverage
XML, but its redirected stdout log was not available afterward, so its exact
passed/skip counts cannot be recovered. Its coverage figures are diagnostic
only and are not comparable to a complete, unmodified event-loop run.

A smaller validator subset was subsequently run without the pipe plugin:
`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 COVERAGE_FILE=/tmp/codex-u10-risk-arithmetic uv run --offline pytest tests/unit/test_risk_validators.py tests/unit/test_unit10_risk_price_band.py tests/unit/test_per_symbol_notional.py tests/unit/test_risk_validators_comprehensive.py tests/unit/test_risk_reduce_only_bypass.py tests/unit/test_daily_loss_enhanced.py tests/unit/test_intraday_pnl_watermark.py tests/unit/test_unit10_loss_stale_boundary.py tests/unit/test_expiry_guard.py tests/unit/test_unit10_risk_limit_boundaries.py -q -n 0 --cov=hft_platform.risk.validators --cov-branch --cov-report=term --cov-fail-under=0`.
It reported `150 passed`; coverage of `risk/validators.py` was 441/533 lines
and 142/194 branches (73.20% branch coverage), as extracted by
`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 COVERAGE_FILE=/tmp/codex-u10-risk-arithmetic uv run --offline coverage json --include='*/risk/validators.py' -o /tmp/codex-u10-risk-arithmetic.json`.
This is evidence for that subset only, not the money-safety inventory or
global coverage. The configured line exclusions remain in effect.

The previously interrupted `test_risk_review_followups.py` was rerun with
`--timeout=30`: 6 passed and one timed out during executor shutdown. Its PnL
attribution test now runs the actual synchronous position update inline and
stubs dedup persistence scheduling; the full file then reported 7 passed.
Executor scheduling and dedup persistence are separate concerns and are not
validated by that modified test. In a temporary test copy, substituting a
zero pre-fill realized baseline caused the PnL assertion to fail.

The new reduction oracle checks 882 position, side and quantity combinations,
plus escape intents, an unavailable position provider, and position-map
filtering. In a temporary test copy, accepting equality at twice the current
position caused the oracle to fail. The expanded validator subset reported
162 passed; `UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 COVERAGE_FILE=/tmp/codex-u10-risk-oracle uv run --offline coverage json --include='*/risk/validators.py' -o /tmp/codex-u10-risk-oracle.json`
reported 482/533 lines and 161/194 branches. This subset includes the restored
follow-up tests as well as the new oracle, so its improvement over the prior
subset cannot be attributed to the oracle alone. It does not establish the
coverage of the full safety-critical inventory.

The additional daily-loss restoration tests check malformed fields, old-day
state, and obsolete peak-drawdown latches. A temporary copy with restoration
validation removed failed its malformed-state assertion. The 174-test subset
above reported 490/533 lines and 167/194 branches, extracted with
`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 COVERAGE_FILE=/tmp/codex-u10-risk-restore uv run --offline coverage json --include='*/risk/validators.py' -o /tmp/codex-u10-risk-restore.json`.

The reduction probe mutates only selected comparison and addition operators
inside `RiskValidator.reduces_position`, one at a time, in isolated child
processes after an unmodified baseline. It reports 6/6 killed by the oracle;
other operators, methods and safety-critical modules are outside its scope.

## Local integration checks on 2026-12-13

`make p0-evidence-check` verifies the original 118 P0 targets against all
ten evidence tables. An edited target, missing command input or unsupported
status fails the check. The checker reads document text without executing
commands. `make harness-check` runs the positive and negative fixtures and
the trace, admission, WAL and hot-path regressions. The new cases in
`tests/unit/test_unit10_branch_closure_execution.py`,
`tests/unit/test_unit10_branch_closure_order.py` and
`tests/unit/test_unit10_branch_closure_risk.py` exercise selected safety
decisions. The full-suite branch count above includes all four safety domains.

`make ci` produces `coverage.xml` and invokes `make coverage-domain`.
Both local and workflow checks now require all nine packages with individual
floors. Coverage exports rooted at the project, package or source directory
use the same floors. Empty, malformed and duplicate package entries fail.
The full report must cover every line and branch in
`src/hft_platform/core/settlement.py`, `src/hft_platform/core/write_all.py`
and `src/hft_platform/risk/admission_journal.py`. An absent file or missing
branch instrumentation fails even if the package average passes.
`tests/unit/test_check_coverage_domains.py` covers each failure and valid
reports. The later four-domain run below closes the local branch target. Global coverage remains below 98%.

## Paired performance gate measured on 2026-12-25

`scripts/roadmap/unit10_paired_gate.py` runs the baseline tree and the
candidate tree in two fresh processes pinned to the same CPU and alternates
short blocks of one benchmark between them, the order in each pair randomized.
Setup, numba compilation and warm-up blocks are not timed. One replicate is a
pair of processes and gives the median of 30 block-pair log ratios per
benchmark (fewer for benchmarks slower than about 6 ms a block). A comparison
is 8 replicates: 20% trimmed mean with a Tukey-McLaughlin 95% interval. It
fails a benchmark unless the whole interval is within +1%. To compare two
checkouts, under the benchmark lock:
`uv run --no-sync python scripts/roadmap/unit10_paired_gate.py compare --baseline OTHER_CHECKOUT`.
It takes about 9 minutes for all 46 benchmarks.

The data were collected with
`uv run --no-sync python scripts/roadmap/unit10_paired_gate.py collect --replicates 200 --pairs 30 --case-seconds 1.5 --cpu N --seed S --out DIR`
in chunks of at most 10 minutes under the lock and stopped at 161 replicates,
of which the report uses 160. The first 8 ran alone (CPU 2, seed 1225); the
rest ran three at a time (CPU 2, 6 and 10, seeds 2000, 3000 and 4000), which
left the time per replicate unchanged. One-minute load during collection was
1.3 to 24, median 4.0. The raw replicates are local files, not committed.
The slowdown was injected into the candidate side as extra operations of the
same benchmark, or as a busy wait where 1% is less than one operation. The
median estimate over comparisons was -0.5% to +1.3% at 1% injected and +3.2% to
+5.8% at 5%. Extra operations do not always add proportional time (the first
operations of a block are the dearer ones), so for some benchmarks the injected
slowdown was smaller than its label and their catch rates are on the low side.

The interval itself behaved as stated: the weaker rule "the whole interval is
above zero" fired in 21 of 920 identical-code comparisons (2.3%, nominal 2.5%),
and in 215, 525 and 893 of 920 at 1%, 2% and 5%. It detects a change and does
not show that a change is within 1%. With 32 replicates (5 comparisons per
benchmark) the gate still failed 62 of 230 identical-code comparisons, so four
times the run time does not meet the target either.

"Smallest detectable" is the slowdown that a threshold set just above the
largest of the 20 identical-code estimates would still catch; it rests on 20
comparisons, so it is rough. Replicate SD is the spread of one pair of
processes, from the median absolute deviation.

| Benchmark | False alarms /20 | Interval half width, median / max | Caught 1% / 2% / 5% | Smallest detectable | Replicate SD |
|---|---:|---:|---|---:|---:|
| `backtest.equity_sampling` | 14 | 1.54% / 2.67% | 12 / 16 / 20 | 2.95% | 1.56% |
| `backtest.fill_recording` | 19 | 1.57% / 4.13% | 17 / 19 / 20 | 2.08% | 1.81% |
| `backtest.fill_stats` | 19 | 3.51% / 5.32% | 20 / 20 / 20 | 4.83% | 3.67% |
| `fast_gate.batch_100` | 13 | 1.12% / 2.32% | 17 / 20 / 20 | 1.52% | 1.33% |
| `fast_gate.batch_1000` | 9 | 1.04% / 1.79% | 18 / 20 / 20 | 1.74% | 1.17% |
| `fast_gate.check_kill_switch` | 16 | 1.28% / 2.72% | 18 / 20 / 20 | 1.81% | 1.38% |
| `fast_gate.check_order_numba_direct` | 18 | 1.30% / 2.05% | 14 / 20 / 20 | 2.19% | 1.39% |
| `fast_gate.check_pass` | 11 | 1.14% / 2.49% | 18 / 20 / 20 | 2.14% | 1.21% |
| `fast_gate.check_reject_price` | 15 | 1.10% / 2.13% | 16 / 20 / 20 | 1.48% | 1.35% |
| `fast_gate.check_reject_qty` | 12 | 0.97% / 1.60% | 18 / 20 / 20 | 1.39% | 1.18% |
| `gate.feature_engine_lob_stats` | 17 | 2.07% / 4.21% | 20 / 20 / 20 | 3.52% | 2.23% |
| `gate.feature_engine_lob_update` | 17 | 1.92% / 4.06% | 20 / 20 / 20 | 3.49% | 2.30% |
| `gate.gateway_process_envelope_obj` | 18 | 2.03% / 5.05% | 20 / 20 / 20 | 3.35% | 2.66% |
| `gate.gateway_process_envelope_typed` | 17 | 2.13% / 2.98% | 20 / 20 / 20 | 2.30% | 2.15% |
| `gate.market_data_callback_parse` | 16 | 1.37% / 2.98% | 18 / 20 / 20 | 3.24% | 1.53% |
| `gate.recorder_batcher_add` | 17 | 1.63% / 2.86% | 20 / 20 / 20 | 3.45% | 1.76% |
| `gate.recorder_map_bidask` | 18 | 1.55% / 3.73% | 20 / 20 / 20 | 3.40% | 1.77% |
| `gate.recorder_map_tick` | 15 | 1.62% / 4.68% | 18 / 19 / 20 | 3.12% | 1.89% |
| `gate.research_backtest` | 15 | 1.69% / 2.57% | 20 / 20 / 20 | 3.37% | 1.90% |
| `gate.research_search` | 17 | 2.25% / 3.47% | 20 / 20 / 20 | 2.60% | 2.68% |
| `gate.risk_create_command_from_typed` | 18 | 1.21% / 3.26% | 20 / 20 / 20 | 2.74% | 1.46% |
| `gate.risk_evaluate` | 18 | 2.15% / 4.08% | 20 / 20 / 20 | 3.85% | 2.41% |
| `gate.risk_evaluate_typed_frame` | 17 | 1.67% / 3.71% | 20 / 20 / 20 | 2.68% | 1.73% |
| `gate.risk_run_approve` | 12 | 1.63% / 4.10% | 19 / 20 / 20 | 6.11% | 2.47% |
| `gate.risk_run_reject` | 18 | 1.91% / 5.41% | 20 / 19 / 20 | 4.16% | 2.35% |
| `gate.risk_typed_frame_view` | 15 | 1.32% / 2.06% | 17 / 20 / 20 | 1.51% | 1.43% |
| `gate.shioaji_callback_dispatch` | 14 | 1.59% / 4.50% | 20 / 20 / 20 | 4.29% | 1.36% |
| `gate.shioaji_callback_soak` | 16 | 2.25% / 4.67% | 20 / 20 / 20 | 3.95% | 2.66% |
| `gate.strategy_noop` | 15 | 2.03% / 3.08% | 20 / 20 / 20 | 2.45% | 2.26% |
| `hotpath.normalize_bidask` | 15 | 1.12% / 2.80% | 20 / 20 / 20 | 1.25% | 1.23% |
| `hotpath.position_update` | 11 | 1.07% / 2.57% | 18 / 20 / 20 | 1.67% | 1.26% |
| `hotpath.scale_book_pair_stats` | 18 | 1.31% / 2.03% | 20 / 20 / 20 | 1.42% | 1.29% |
| `kernel.feature_process` | 13 | 1.00% / 1.86% | 20 / 20 / 20 | 1.60% | 1.04% |
| `kernel.ledger_admit_reject_unsent` | 15 | 1.35% / 2.52% | 19 / 20 / 20 | 1.62% | 1.53% |
| `kernel.lob_apply` | 14 | 2.77% / 4.16% | 19 / 20 / 20 | 4.60% | 2.74% |
| `kernel.md_normalize_row` | 17 | 3.88% / 6.01% | 20 / 20 / 20 | 4.63% | 4.02% |
| `kernel.order_gate_admit_release` | 12 | 1.18% / 2.40% | 20 / 20 / 20 | 2.49% | 1.12% |
| `kernel.risk_decide_new` | 11 | 1.06% / 1.86% | 19 / 20 / 20 | 1.60% | 1.33% |
| `lob.process_event` | 15 | 1.24% / 2.09% | 20 / 20 / 20 | 3.01% | 1.30% |
| `normalizer.bidask_decimal` | 17 | 1.88% / 3.78% | 20 / 20 / 20 | 3.11% | 1.89% |
| `normalizer.bidask_float` | 18 | 1.97% / 4.43% | 19 / 20 / 20 | 2.36% | 2.25% |
| `normalizer.tick_decimal` | 16 | 1.71% / 3.52% | 20 / 20 / 20 | 2.89% | 1.81% |
| `normalizer.tick_float` | 17 | 1.74% / 2.88% | 19 / 19 / 20 | 2.89% | 1.91% |
| `pending_exposure.cancel` | 17 | 2.22% / 3.86% | 20 / 20 / 20 | 3.63% | 2.42% |
| `pending_exposure.fill` | 16 | 1.79% / 2.85% | 20 / 20 / 20 | 3.54% | 1.88% |
| `pending_exposure.reserve` | 16 | 1.98% / 3.38% | 20 / 20 / 20 | 3.66% | 2.23% |

Not covered, so the row would stay NOT_MET even without the noise:
`recorder_ck_columnar_write_ms` and `test_darwin_gate_sla.py` need a
ClickHouse server; `recorder_wal_atomic_stress_ratio` measures disk
contention; `latency_test.py` is a concurrent service run; the parity
mismatch rate and soak calls per dispatch are not times;
`micro_bench_normalizer.py` and `micro_bench_lob.py` compare alternative
snippets rather than platform code; the owner-call latency and bucket-pressure
sections of `micro_bench_pending_exposure.py` are not included. Of the
platform paths, `OrderAdapter`, the service event loops, quote ingress,
execution normalization, rate limiting and the Greeks kernels have no case.

Instruction counting was not available: neither `perf` nor `valgrind` is
installed, and `perf_event_open` for the hardware instruction counter fails
with "No such file or directory" on this virtual machine. CPU pinning fixes the
virtual CPU only; the host may still move it between physical cores. Both
sides of the measured comparisons were one checkout, so the figures do not
include the layout differences that a real code change also brings.

## CI workflow changes are in a separate PR

The edits to `.github/workflows/ci.yml` and `.github/workflows/deploy.yml`, with their two tests, are
not part of this branch. They will be proposed in a separate CI pull request.

## Required checks and completion criteria

The harness uses `scripts.required_tests` for its mandatory pytest selections.
A skip at collection or runtime, deselection, XFAIL or XPASS fails the selection.
An ordinary failure keeps pytest's nonzero exit status. The full unit suite
reports its other skips and expected failures separately. The risk-to-execution
integration case now supplies the actual position store, waits for the order
mapping, and confirms replay cannot add a second position delta to the book.

`make p0-evidence-check` validates the pinned specification, tables and command
references. `make p0-completion-check` additionally refuses any row for which
either scope lacks MET. Both inspect recorded evidence only. Measurements and
external verification are still required. The completion target is intentionally
separate from the per-change checks so outstanding production work stays visible.

The individual coverage gate requires all lines and branches for the gateway
deduplication store, snapshot writer, exposure store, execution normalizer,
automatic recovery, fill validation and shared metric writer in addition to the earlier protected
files. Missing instrumentation and missing files fail even when a package
exceeds its floor. Strict mypy also runs on the three new runtime modules.


## PR test feedback sample on 2026-12-14

Read-only query of the latest 100 pull request workflow runs across workflows
at sampling time using `gh run list --event pull_request --limit 100 --json workflowName,status,conclusion,createdAt,updatedAt,databaseId,headSha`.
There were 19 CI runs, including two still in progress. For the 17 completed
runs created from 2026-12-03 14:04:00 UTC through 2026-12-14 06:54:15 UTC,
the paginated Actions jobs endpoint with `filter=all` returned 17 first-attempt
Tests & Coverage jobs, 12 successful and five failed. The elapsed seconds from
workflow creation to job completion, including queue time, were
653, 668, 669, 752, 780, 827, 864, 903, 903, 910, 924, 981, 999, 1003, 1086,
1112 and 1123. Nearest-rank P95 is the 17th observation. This measures the
full job. A separate critical-test milestone is unavailable. Failed jobs
alone cannot establish the flaky-test rate.

PR #767 was open at head `dd0f0256b` with an empty check rollup when queried.
The sample provides no artifact signatures, independent build hashes,
deployment approvals, continuous configuration comparison, vulnerability
inventory or timed rollback. Those rows remain unverified.

## Same-code comparison on 2026-12-14

Ran `uv run --no-sync python -m pytest tests/benchmark --no-cov --benchmark-only --benchmark-json=/tmp/p0remaining-benchmark-a.json -q -n 0`
and repeated with `/tmp/p0remaining-benchmark-b.json`. Each had three passes
and seven skips. The 1% gate exited 1. Checks were running concurrently, and
the two samples used identical source. The observed variation exceeds the
tolerance and cannot be attributed to a change in source.

| Benchmark | Rounds A / B | Median A / B (μs) | Change |
|---|---:|---:|---:|
| Scale book pair stats | 6,836 / 1,988 | 34.278 / 40.300 | +17.570% |
| Normalize bid/ask | 8,892 / 9,349 | 34.399 / 39.101 | +13.669% |
| Position update | 70,747 / 69,750 | 2.604 / 2.547 | −2.189% |

## Four-domain branch verification on 2026-12-14

Generate the full report with `make ci PYTEST_XDIST_AUTO_NUM_WORKERS=4`
before running the table command. The checker validates the file inventory
against the four source directories and cross-checks the per-line branch
counts against the XML totals. The prior report failed with 148 missing
branches. The new report has no missing branches in these domains.

| Domain | Prior | Current |
|---|---:|---:|
| Execution | 1,306/1,306 | 1,306/1,306 |
| Gateway | 532/532 | 532/532 |
| Order | 1,515/1,586 | 1,584/1,584 |
| Risk | 1,691/1,768 | 1,764/1,764 |

Three redundant decisions account for six fewer branch outcomes. Phantom
expiry now carries the already-checked immutable claim out of the lock.
Known deals return before new orphan slot allocation. Within an existing
de-escalation, WARM is the only remaining state after HALT and STORM.
No coverage exclusion or target changed. The report measures local source
coverage, including the interpreted command-consumer parity tests. It does
not attest to the deployed binary or a hosted workflow run.
