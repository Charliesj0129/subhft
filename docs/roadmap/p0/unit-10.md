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
| 全域 Test Coverage | ≥98% | `make ci PYTEST_XDIST_AUTO_NUM_WORKERS=10` | 2026-12-19 at `f712824ec`: 64,035/67,231 lines and 20,152/21,750 branches, 94.61% combined. | NOT_MET | NOT_MET | 27,650 passed, 20 skipped, 14 xfailed. All 40 package floors passed. The branch is local; no hosted run exists. |
| 資金安全關鍵 Branch Coverage | 100% | `uv run --no-sync python scripts/roadmap/unit10_branch_check.py coverage.xml` | 2026-12-14 covered 5,186/5,186 branches (100%) | MET | NEEDS_GITHUB | Execution 1,306/1,306, gateway 532/532, order 1,584/1,584, risk 1,764/1,764. Requires a full CI report from the same revision for hosted verification. |
| Mutation Testing Score | ≥98% | `UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_boundary_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_arithmetic_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_reduction_mutation_probe.py` | Bounded negation: 30/30 killed; boundary: 16/16; arithmetic: 15/15; reduction: 6/6. Each had 0 survived, 0 timeout and 0 error. | NOT_MET | NOT_MET | Only selected operators in six validators' `check` methods and `RiskValidator.reduces_position`; no whole-project mutant inventory or score. Baselines run first, and setup/teardown failures, skips and timeouts are not counted as kills. The negation probe does not include the boundary test file. |
| 安全關鍵可殺死 Mutants 通過率 | 100% | `UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_boundary_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_arithmetic_mutation_probe.py`<br>`UV_CACHE_DIR=/tmp/codex-u10-uv UV_NO_SYNC=1 uv run --offline python scripts/roadmap/unit10_reduction_mutation_probe.py` | These bounded probes killed 30/30 negation, 16/16 boundary, 15/15 arithmetic and 6/6 reduction mutants; six boundary mutants survived before the added tests. | NOT_MET | NOT_MET | These 67 mutations are not the complete safety-critical inventory; equivalence and killability outside this subset remain unclassified. |
| Flaky Test Rate | ≤0.001% | Historical integration subset; CI changes are deferred | 20/20 historical runs passed; not revalidated in this branch. | NOT_MET | NEEDS_GITHUB | The subset does not measure the global rate. |
| 效能 Regression 容忍度 | ≤1% | `uv run --no-sync python scripts/roadmap/unit10_performance_gate.py --baseline /tmp/p0remaining-benchmark-a.json --current /tmp/p0remaining-benchmark-b.json` | 2026-12-14 FAILED. Two of three medians exceeded 1% (+17.570%, +13.669%). | NOT_MET | NEEDS_GITHUB | Two local same-code runs lack isolation and ≥1M samples; they do not establish a code regression. Committed 6-entry baseline mismatches the current 3-entry suite. Benchmark-scope changes are deferred to the CI pull request. |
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
