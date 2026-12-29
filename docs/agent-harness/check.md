# The check command (task T08)

`make harness-verify` runs the checks related to a change and sorts every red. It reads the changes since the merge base with `origin/main`, committed or not.

## What it runs

| Check | When | Compared with the branch point by |
|---|---|---|
| `make test-changed` (`scripts/select_tests.py`, `scripts/base_failures.py`) | always | `scripts/base_failures.py`, when a test fails |
| comment ratchet | a Python file changed | running it again there, when it is red |
| `ruff check`, `ruff format --check` on the changed files | a Python file under `src/` or `tests/` changed | the same |
| `scripts/check_discipline.py --ci`, `mypy` | a Python file under `src/` changed | the same |

It does not run integration tests, benchmarks, the security scans, `make harness-check` or the other gates of `make check`.

## Verdict

| Verdict | Exit | Meaning |
|---|---|---|
| green | 0 | selected tests ran, at least one passed, and no check is red |
| red | 1 | at least one red, of any class |
| unverified | 3 | nothing red, but no changed file, an empty selection, no passing test, or no level |

Green covers only the selected tests and the checks above. It does not say that every changed file was tested.

The text report goes to the screen and the JSON to `.runtime/harness-check/last.json`: status, level (from `scripts/harness_level.py`), judge-class mark, changed files, each red with its class, evidence line and note, the reasons for unverified, and `sibling_places`, which stays empty until the flow map (T12) exists.

## Sorting rules

A failing test is taken through these in order:

1. it fails the same way at the branch point: **main-already-red**;
2. its reason is a pytest timeout, a connection or disk error, a missing third-party module or a crashed worker: **environment**;
3. nothing was compared with the branch point: **unsorted**;
4. it imports a changed module (`select_tests.select`), or its reason names a changed file, and the test file itself did not change: **product**;
5. only files under `tests/` changed besides documents: **test**;
6. anything else: **unsorted**.

Rule 4 follows imports of `hft_platform` modules only, so a failing test of a changed script is unsorted unless its reason names the script.

A finding of a static check is main-already-red if the same finding (line numbers ignored) is at the branch point, test or product if it names a changed file (under `tests/`, or elsewhere and not a document), and otherwise unsorted. Only blocking discipline findings count.

A dependency resolution error is environment, or unsorted if the change edits dependency files. A check that timed out, was killed, lacks a program or cannot reach a host is environment. Any other red is unsorted.

## Past runs, sorted by an agent

The 20 newest failed pull-request runs of `ci.yml` on 2026-12-26, sorted by `scripts/harness_check.py --log` from `gh run view --log-failed`. The branch point is the last `main` run started before each one; where that run failed, its log is the comparison. CI tests the merge with `main`, so this is close to what ran but not certain to be the same.

This is not a blind test. I wrote the rules after reading these logs. I did not change a rule to move a class towards my reading; where the two differ, the rules' class is in the table and my reading is beside it. My readings come from the logs and file lists only: I reran no test.

Totals: 28 reds. unsorted 19, main-already-red 2, product 5, environment 2, test 0.

| Run | Class | Evidence line | My reading | Doubt |
|---|---|---|---|---|
| 51642336595 | unsorted | `FAILED tests/unit/test_dlq_fsync.py::test_dlq_write_calls_fsync - assert 3 == 2` | flaky test (nothing the change edits is near the DLQ) | not rerun; `assert 3 == 2` counts fsync calls, so another cause is possible |
| 51600636975 | main-already-red | `FAILED tests/unit/test_system_halt_drain.py::TestGracefulReset::test_graceful_reset_clears_all_components - assert <StormGuardState.HALT: 3> == <Storm...` | agree | main failed the same test with the same reason 23 minutes earlier; it looks intermittent |
| 51391758544 | unsorted | `FAILED tests/unit/test_incident_replay.py::TestSummary::test_unreviewed_list_excludes_commits_a_record_cites - TypeError: 'int' object is not subscrip...` | product: the change edits `docs/incidents/incident_inventory.yaml` or related data the test reads | not verified; the test does not import any changed module |
| 51389659542 | product | `HIGH: [HFT-D004] src/hft_platform/services/startup_reconciler.py:294 — (HFT-D003) this file has 3 of these and may have 0: every error ends here, also...` | agree | three findings in one file, one row each |
| 51389659542 | product | `HIGH: [HFT-D004] src/hft_platform/services/startup_reconciler.py:313 — (HFT-D003) this file has 3 of these and may have 0: every error ends here, also...` |  |  |
| 51389659542 | product | `HIGH: [HFT-D004] src/hft_platform/services/startup_reconciler.py:322 — (HFT-D003) this file has 3 of these and may have 0: every error ends here, also...` |  |  |
| 51389661488 | unsorted | `[Darwin Gate] FAILED — 1 regression(s) detected:` | environment (runner noise): only build requirements changed, raw time +2.8%, normalised +31.9% | a dependency change can slow code, so noise is not proven |
| 51389657595 | unsorted | `FAILED tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod - AssertionError: Service property mismatches betwe...` | product: the compose image was raised without the locked file | rules cannot link a test to a YAML file it reads |
| 51389657803 | unsorted | `error: No solution found when resolving dependencies for split (markers: python_full_version == '3.13.*' and sys_platform == 'emscripten'; included: h...` | product or environment: the lock cannot be resolved once `pyproject.toml` is edited | high; the same resolver error may hit any edit of that file |
| 51084856806 | unsorted | `FAILED tests/unit/test_order_timeout_is_unknown_not_failed.py::test_a_late_trade_records_its_real_duration_and_broker_stamp - AssertionError: conditio...` | flaky timing wait: the change edits only the history ingest code and its docs | not rerun; a polling deadline could also be counted as a timeout (environment) |
| 51048813137 | unsorted | `error: No solution found when resolving dependencies for split (markers: python_full_version == '3.13.*' and sys_platform == 'emscripten'; included: h...` | as 51389657803 | high |
| 51048747146 | unsorted | `FAILED tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod - AssertionError: Service property mismatches betwe...` | as 51389657595 |  |
| 51048337896 | unsorted | `FAILED tests/unit/test_quarantine_control_plane_safety.py::test_the_directory_entry_is_fsynced_after_the_rename - AssertionError: the rename was not f...` | flaky or order-dependent: the change does not touch the quarantine code by its file list | not rerun |
| 51038871641 | main-already-red | `pillow 13.0.0  CVE-2026-137940` | agree | GitHub returns at most 300 changed files, so the file list of this run is cut |
| 50978679327 | unsorted | `pillow 13.0.0  CVE-2026-137940` | environment or external: a new advisory for a package the change does not touch | main was green when the run started and red with the same advisory 22 minutes later |
| 50754534752 | unsorted | `error: No solution found when resolving dependencies for split (markers: python_full_version == '3.13.*' and sys_platform == 'emscripten'; included: h...` | as 51389657803 | high; the job shows bandit and licence failures too, which follow from the failed install |
| 50586517996 | unsorted | `FAILED tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod - AssertionError: Service property mismatches betwe...` | as 51389657595 |  |
| 50474577853 | environment | `FAILED tests/unit/test_critical_metrics_inventory.py::test_the_real_inventory_passes_every_check_including_the_exposition - Failed: Timeout (>10.0s) f...` | possibly product: the change edits `scripts/critical_metrics_check.py` and `scripts/dead_metrics_scan.py`, which these two tests run | **high**; the rule calls every pytest timeout environment, as the task requires, and so can hide a change that made code slow |
| 50474577853 | environment | `FAILED tests/unit/test_dead_metrics_scan.py::test_the_real_registry_parses_and_defines_many_metrics - Failed: Timeout (>10.0s) from pytest-timeout.` |  |  |
| 49467610380 | unsorted | `FAILED tests/unit/test_writer_retry.py::TestDataWriterRetry::test_connect_retry_on_failure - AssertionError: 464 != 2` | flaky test (a time stub shared between threads) | not rerun |
| 49458211272 | unsorted | `HIGH: [HFT-T001] src/hft_platform/hotpath/control.py:260 — thread target 'RiskPublisher.start.run' (Thread started at line 263) has a while loop whose...` | product for all four: the change adds the thread-loop rule and leaves two places that break it | the findings name files the change did not edit; the two tests are not tied to them by the rules |
| 49458211272 | unsorted | `HIGH: [HFT-T001] src/hft_platform/recorder/wal.py:827 — thread target 'WALBatchWriter._flush_timer_loop' (Thread started at line 320) has a while loop...` |  |  |
| 49458211272 | unsorted | `FAILED tests/unit/test_comment_ratchet.py::test_the_real_repository_is_within_its_baseline - AssertionError: assert 1 == 0` |  |  |
| 49458211272 | unsorted | `FAILED tests/unit/test_discipline_thread_loops.py::test_src_has_no_thread_loop_outside_the_exemptions - AssertionError: thread-target loop(s) with no ...` |  |  |
| 49458154327 | product | `scripts/ops/egress_watchdog.py: 2 comment line(s) (no baseline entry)` | product for the third red too: same cause as the two findings | the test reason `assert 1 == 0` names no file |
| 49458154327 | product | `scripts/ops/host_preflight.py: 8 comment line(s) (no baseline entry)` |  |  |
| 49458154327 | unsorted | `FAILED tests/unit/test_comment_ratchet.py::test_the_real_repository_is_within_its_baseline - AssertionError: assert 1 == 0` |  |  |
| 49378413078 | unsorted | `FAILED tests/unit/test_latency_gate_bench_contract.py::test_bench_stub_adapter_has_every_member_the_gateway_calls_on_the_adapter - AssertionError: ass...` | product or test: the change edits the latency bench and adds this test | not verified which side is wrong |

On 2026-12-29 at 14:28 the owner answered "照建議，繼續跑" (go on as advised) to a list that named the classes in the table; nothing shows that they read this page. The classes stand and the rules stay as they are. So a test that reads a changed file, such as the compose parity test, does not count as linked, and a pytest timeout stays environment also when the change edits the code the test runs (run 50474577853).

## Selected set against full set

The selection for each commit was computed with today's `scripts/select_tests.py` on that commit's `tests/unit`. These runs had 15 failing tests; the selection held 4 and missed 11. Run 50474577853's two were held only in a selection of 407 files.

| Run | Failing test the selection missed | Files selected | Why |
|---|---|---|---|
| 51642336595 | `tests/unit/test_dlq_fsync.py::test_dlq_write_calls_fsync` | 3 | no import of a changed module |
| 51600636975 | `tests/unit/test_system_halt_drain.py::TestGracefulReset::test_graceful_reset_clears_all_components` | 0 | the change is one workflow file |
| 51391758544 | `tests/unit/test_incident_replay.py::TestSummary::test_unreviewed_list_excludes_commits_a_record_cites` | 66 | the test reads data files |
| 51389657595 | `tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod` | 0 | integration test; only `tests/unit` is selected |
| 51084856806 | `tests/unit/test_order_timeout_is_unknown_not_failed.py::test_a_late_trade_records_its_real_duration_and_broker_stamp` | 0 | the change is under `research/` |
| 51048747146 | `tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod` | 0 | integration test |
| 51048337896 | `tests/unit/test_quarantine_control_plane_safety.py::test_the_directory_entry_is_fsynced_after_the_rename` | 2 | no import of a changed module |
| 50586517996 | `tests/integration/test_prod_compose_parity.py::test_service_properties_match_base_plus_prod` | 0 | integration test |
| 49467610380 | `tests/unit/test_writer_retry.py::TestDataWriterRetry::test_connect_retry_on_failure` | 2 | no import of a changed module |
| 49458211272 | `tests/unit/test_comment_ratchet.py::test_the_real_repository_is_within_its_baseline` | 55 | the test scans the whole repository |
| 49458154327 | `tests/unit/test_comment_ratchet.py::test_the_real_repository_is_within_its_baseline` | 2 | the test scans the whole repository |

A change to `scripts/`, workflows, compose files, data or `research/` selects a test only if the test file itself changed. When nothing is selected, the verdict is unverified, not green. A non-empty selection can still miss, as above; the full set stays with CI and, later, `submit`.
