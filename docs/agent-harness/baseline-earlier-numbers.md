# Earlier-analysis numbers: re-derivation (T01, open part)

Part of the [agent harness](README.md). Task T01 in [stage 0](stages/stage-0.md). Each number from
[open-questions.md](design/open-questions.md) that [baseline.md](baseline.md) had not settled is given one verdict:
**confirmed**, **corrected** (new number and definition), or **not reproducible** (with the missing record).
Nothing here changes the design documents; that is a later decision for the owner.

Recomputed on 2026-12-26. Git history read at `origin/main` bedcf5beb; the worktree was at `d698169e0` on
`feat/agent-harness-stage0` when the file was written (the branch moved during the work; no commit was made here).
Agent session transcripts were not read. Raw CI and run records are kept outside the repository.

## Summary

| # | Earlier number | Verdict | Result |
|---|---|---|---|
| 1 | 46 test files in no CI job | confirmed | 46 (definition below) |
| 2 | 9 test functions in 6 files broken by os.fsync noise | not reproducible | 14 functions in 8 files patch `os.fsync` on main; the list of 9 is not recorded |
| 3 | 4 drill logs passed though the ClickHouse login failed | not reproducible | no drill log exists in either checkout or in git; record missing |
| 4 | 45 of 60 red nightly runs not caused by the product | not reproducible | names settle 0 runs as product-free; 7 are dependency-audit only, 53 unclear |
| 5 | 25 to 26 of 43 past fixes missed a sibling place | corrected | 26 (rater A) and 25 (rater B) of 43 cases; 33 of the 43 are later fixes, the rest are other case kinds |
| 6 | 15 of 26 later defects of a known kind; old checks caught 2 | confirmed | 15 of 26 have an earlier kin; the 2 caught are both among the 15 |
| 7 | 4 of 15 self-declared completions wrong | not reproducible | no record of the 15 completions; closest record does not give this count |
| 8 | 78 to 86% of run time waiting for commands | confirmed as record arithmetic; inputs not reproducible yet | 78% and 86% follow from the study's own totals; the totals come from raw run logs outside the repository, so this needs the owner's decision on those records |
| 9 | 6 of 8 tasks solved alike with and without tools | confirmed | 6 of 8 without tools and 6 of 8 with tools, same two tasks failed (record only; raw logs not in git) |

## 1. Test files in no CI job: confirmed, 46

Definition: a test file is in a CI job if a CI-triggered pytest command runs it. Commands used:

- `git ls-files tests | grep -E '(^|/)test_[^/]*\.py$'` gives 1,774 test files.
- CI targets were taken from `.github/workflows/ci.yml` (`make` calls) and expanded with `make -n` (targets: test-unit-ci,
  test-integration-ci, feature-parity, test-critical, benchmark-ci, benchmark-darwin-gate, test-clickhouse-writer-smoke,
  drill-gateway-wal-hardening, research-check, harness-check and others). Raw pytest lines in `ci.yml` were checked too.
- Directories run in full: `tests/unit` (test-unit-ci), `tests/integration` (`-m "not slow"`, slow-only files are counted as run),
  `tests/research` and `tests/unit/research` (`scripts/research_check.py`), `tests/bench`, `tests/benchmark`.
- Single files run: `tests/system/test_clickhouse_writer.py` (one test function) and `tests/spec/test_replay_safety_contract.py`
  (drill bundle).
- Rule: `1774 - 1728 = 46`, the 46 files below.

The 46 files (computed with a JavaScript filter over `git ls-files`):

- `tests/acceptance/test_end_to_end_recording.py`
- `tests/acceptance/test_order_fill_recording.py`
- `tests/blackbox/test_cli_blackbox.py`
- `tests/chaos/test_playbook_broker_disconnect.py`
- `tests/chaos/test_playbook_clickhouse_down.py`
- `tests/chaos/test_playbook_disk_full.py`
- `tests/chaos/test_playbook_feed_gap.py`
- `tests/chaos/test_playbook_position_drift.py`
- `tests/chaos/test_playbook_wal_replay_drill.py`
- `tests/chaos/test_queue_chaos.py`
- `tests/chaos/test_queue_overflow.py`
- `tests/chaos/test_storm_guard_halt.py`
- `tests/chaos/test_stormguard_chaos.py`
- `tests/e2e/test_01_control_plane.py`
- `tests/e2e/test_02_market_data_plane.py`
- `tests/e2e/test_03_decision_plane.py`
- `tests/e2e/test_04_execution_plane.py`
- `tests/e2e/test_05_persistence_plane.py`
- `tests/e2e/test_06_observability_safety_plane.py`
- `tests/e2e/test_07_alpha_governance_plane.py`
- `tests/load/test_chaos.py`
- `tests/load/test_throughput.py`
- `tests/regression/test_regressions.py`
- `tests/spec/test_execution_normalizer_invariants.py`
- `tests/spec/test_financial_precision_contract.py`
- `tests/spec/test_invariants.py`
- `tests/spec/test_market_data_normalizer_invariants.py`
- `tests/spec/test_normalizer_invariants.py`
- `tests/spec/test_order_lifecycle_contract.py`
- `tests/spec/test_position_conservation.py`
- `tests/spec/test_position_invariants.py`
- `tests/spec/test_price_precision_invariants.py`
- `tests/spec/test_price_scaling_invariants.py`
- `tests/spec/test_replay.py`
- `tests/spec/test_resilience.py`
- `tests/stress/test_event_bus_stress.py`
- `tests/stress/test_gateway_pipeline_stress.py`
- `tests/stress/test_order_adapter_stress.py`
- `tests/stress/test_pipeline_stress.py`
- `tests/stress/test_queue_backpressure.py`
- `tests/system/test_e2e_trading_day_sim.py`
- `tests/test_execution_flow.py`
- `tests/test_failure_drills.py`
- `tests/test_recorder_pipeline.py`
- `tests/test_risk_order.py`
- `tests/test_strategy_sdk.py`

Caveats: `make test-collection-check` imports the whole `tests/` tree in the lint job. Under a collection-only definition the
count would be 0, so the verdict uses execution. `scripts/run-chaos-drill.sh` runs five chaos playbooks, but no CI job calls it
(it is a manual drill). Slow-marked tests inside integration files were not counted separately.

## 2. os.fsync noise: not reproducible

Commands: `git grep -l -E 'setattr\(os, ?"fsync"|patch\("os\.fsync' origin/main -- tests`, then each test function
(`def test_*`, by indentation) whose body patches `os.fsync` (monkeypatch, `patch`, or aliasing) is listed.

- On `origin/main`: **14 test functions in 8 files**. Of these, two assert an exact fsync call count (`call_count == 2` and
  `len(captured_modes) == 2`), both in `tests/unit/test_batcher_emergency_fsync.py`.
- The fix named in the history, `8aa7bea5d` ("ignore other threads' fsyncs in the fill-window test"), changes
  `tests/unit/test_unit10_safety_fill_dedup.py`. That file is not on `origin/main`; it exists only on feature branches.
- The #820 commit body (`8e4d5ca28`) describes the DLQ-writer count fix in the same way, but names no list of functions.

The "9 functions in 6 files" list is not recorded anywhere. Other definitions give other counts (for example 2 functions
in 1 file for exact-count assertions). The owner needs to supply the list or the definition. Functions on main, for reference:

- `tests/unit/test_batcher_emergency_fsync.py` test_fsync_called_on_successful_dump
- `tests/unit/test_batcher_emergency_fsync.py` test_flush_called_before_fsync
- `tests/unit/test_batcher_emergency_fsync.py` test_fsync_not_called_on_empty_buffer
- `tests/unit/test_batcher_emergency_fsync.py` test_fsync_failure_does_not_raise
- `tests/unit/test_batcher_emergency_fsync.py` test_fsync_receives_valid_file_descriptor
- `tests/unit/test_dlq_fsync.py` test_dlq_write_calls_fsync
- `tests/unit/test_execution_router_coverage2.py` test_persist_fill_dedup_inner_exception_cleans_tmp
- `tests/unit/test_unit08_latch_integrity.py` test_audit_directory_sync_failure_preserves_stop
- `tests/unit/test_unit09_archive_collision.py` test_archive_directory_fsync_failure_retains_source
- `tests/unit/test_unit09_directory_sync_coalescing.py` test_background_timer_completes_a_coalesced_directory_sync_after_the_window
- `tests/unit/test_unit09_directory_sync_coalescing.py` test_failed_batch_directory_sync_stays_owed_and_the_next_flush_retries_it
- `tests/unit/test_unit09_recorder_single_copy.py` test_emergency_dump_failing_before_publication_still_reinjects_rows
- `tests/unit/test_unit09_recorder_single_copy.py` test_emergency_fsync_does_not_run_on_the_event_loop
- `tests/unit/test_wal_resilience.py` test_atomic_write_cleans_up_on_fsync_failure

## 3. Drill logs that passed with a failed ClickHouse login: not reproducible

- `scripts/run-chaos-drill.sh` writes its log to `outputs/drills/chaos-drill-YYYYMMDD.log`. The directory is untracked.
- `outputs/drills` does not exist in `/home/charlie/hft_platform` or in this worktree. A search of `/home/charlie/hft_platform`
  and `/home/charlie/hft_worktrees` for `chaos-drill-*` found nothing.
- No drill log is tracked in git (`git ls-files outputs` is empty), so no committed log shows a login failure.
- The script records PASS or FAIL from the pytest exit code only, so a log cannot show a failed login by itself.

Missing record: the four logs. The stage-2 gate that cites them ([stage-2.md](stages/stage-2.md)) needs the logs or a new
source.

## 4. Red nightly CI runs not caused by the product: not reproducible by names

Window: scheduled runs of `ci.yml`, created 2026-10-11 to 2026-12-24. Command:
`gh run list --workflow ci.yml --event schedule --limit 200 --json databaseId,conclusion,createdAt,headSha`. The 200 runs
reach back to 2026-06-08, so the window is complete. The window holds **74 runs, 60 failed, 14 succeeded** (no cancelled runs).
For each failed run, `gh run view <id> --json jobs` was read and the failed jobs and steps (conclusion `failure` or
`timed_out`) were kept. All 60 runs had at least one named failed step; no API call failed.

Failing jobs, counted per run (a run can fail in more than one job): Recorder CK + WAL drills in 39 runs, Security Scan in 24,
Tests & Coverage or Integration Tests in 14 (unit tests 10 step failures, integration 4), Rust clippy in 7, lint float-gate in 6,
Benchmark Darwin gate in 2.

Classification by names only (no job logs were read):

- **not product by name**: the only failed step is `Run pip-audit` (a dependency audit). 7 runs: 50939466555, 49082834280, 47722515355, 47587345402, 43772461664, 43649105499, 40594923321. The name
  does not show whether the cause is a new advisory or the locked dependency set, so this is not a confirmed non-product cause.
- **unclear**: every other run. A failed test or gate step does not show whether the product or the test or the runner is at fault.
- **confirmed not caused by the product: 0**.

So the earlier 45 cannot be reproduced; its definition is not recorded, and the names do not support it. Settling it needs
the failed-job logs (`gh run view --log-failed`), which were outside the read-only budget of this step.

| Run id | Created (UTC) | Head | Failed job :: step | Name-based class |
|---|---|---|---|---|
| 51683665808 | 2026-12-24 | 9a253651a | Run risk/gateway perf gate (heavier drills) | unclear |
| 51462371023 | 2026-12-23 | a13e78085 | Run unit tests with coverage | unclear |
| 51197104573 | 2026-12-22 | 03a88dbb2 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 50939466555 | 2026-12-22 | 13287fb0a | Run pip-audit | not product by name |
| 50684493268 | 2026-12-20 | 579d43a1b | Run unit tests with coverage | unclear |
| 50171633903 | 2026-12-17 | 7c986dc3c | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 49560332089 | 2026-12-15 | 4b4e869b0 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 49082834280 | 2026-12-13 | 5aaa2713b | Run pip-audit | not product by name |
| 48959759010 | 2026-12-12 | 40f30edf3 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 48752905969 | 2026-12-11 | 40f30edf3 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 48498423248 | 2026-12-10 | 4d0cc8f53 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 48223901997 | 2026-12-09 | 4d0cc8f53 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 47999912730 | 2026-12-08 | 4d0cc8f53 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 47722515355 | 2026-12-07 | 4d0cc8f53 | Run pip-audit | not product by name |
| 47587345402 | 2026-12-06 | 4d0cc8f53 | Run pip-audit | not product by name |
| 47188539094 | 2026-12-03 | 4036dd6fa | Run integration tests | unclear |
| 46911678102 | 2026-12-02 | 4036dd6fa | Run integration tests | unclear |
| 46608508307 | 2026-12-01 | 4036dd6fa | Run integration tests | unclear |
| 46329663598 | 2026-11-30 | 4036dd6fa | Run integration tests ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 46203448086 | 2026-11-28 | 24dea4b1d | Darwin Gate - Regression Check | unclear |
| 45924861585 | 2026-11-27 | de3ea8c57 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 45738659504 | 2026-11-26 | 9af1e2aee | Run recorder perf gate (CK + WAL stress drills) ; Darwin Gate - Regression Check | unclear |
| 45323257718 | 2026-11-24 | 823eed62a | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 45084652951 | 2026-11-22 | 6ccb84bc8 | Run pip-audit ; Run unit tests with coverage ; Run clippy ; Detect float in financial paths | unclear |
| 44962085583 | 2026-11-21 | 6ccb84bc8 | Detect float in financial paths ; Run unit tests with coverage ; Run pip-audit ; Run clippy | unclear |
| 44841227827 | 2026-11-21 | 6ccb84bc8 | Run unit tests with coverage ; Run clippy ; Detect float in financial paths ; Run pip-audit | unclear |
| 44648218072 | 2026-11-20 | 6ccb84bc8 | Run unit tests with coverage ; Detect float in financial paths ; Run clippy ; Run pip-audit | unclear |
| 44430345201 | 2026-11-19 | 6ccb84bc8 | Run clippy ; Run pip-audit ; Run unit tests with coverage ; Detect float in financial paths | unclear |
| 44212961022 | 2026-11-18 | 6ccb84bc8 | Run pip-audit ; Detect float in financial paths ; Run unit tests with coverage ; Run clippy | unclear |
| 43999164403 | 2026-11-17 | 58c02afb9 | Run pip-audit ; Run clippy ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 43772461664 | 2026-11-15 | 58c02afb9 | Run pip-audit | not product by name |
| 43649105499 | 2026-11-14 | 86b98f0a6 | Run pip-audit | not product by name |
| 43529374154 | 2026-11-13 | 86b98f0a6 | Run pip-audit ; Run recorder perf gate (CK + WAL stress drills) | unclear |
| 43130571738 | 2026-11-12 | 062293d3e | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 42924742978 | 2026-11-10 | 99cfc6301 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 42737502064 | 2026-11-10 | fb95ddc40 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 42529528828 | 2026-11-08 | 61b96ab95 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 42419126037 | 2026-11-07 | d1c515639 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 42131711386 | 2026-11-05 | d1c515639 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 41936704553 | 2026-11-04 | 9cf239be0 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 41739814020 | 2026-11-03 | 9cf239be0 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 41557446540 | 2026-11-03 | 11386889f | Run unit tests with coverage | unclear |
| 41356074434 | 2026-11-01 | 74af8ee1a | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 41138679202 | 2026-10-30 | 91df02707 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 40594923321 | 2026-10-27 | e4c1a9864 | Run pip-audit | not product by name |
| 40415145133 | 2026-10-26 | ebda565d1 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 40132342617 | 2026-10-24 | db2bd10cb | Run pip-audit ; Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 40027538567 | 2026-10-23 | db2bd10cb | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39860145250 | 2026-10-22 | 644202765 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39682123008 | 2026-10-21 | 5f483d270 | Run pip-audit ; Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39502940460 | 2026-10-20 | 961fff2af | Run pip-audit ; Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39335486949 | 2026-10-19 | 961fff2af | Run pip-audit ; Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39165505251 | 2026-10-18 | 961fff2af | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 39068110961 | 2026-10-17 | 53f8b8158 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 38969446185 | 2026-10-16 | 53f8b8158 | Run recorder perf gate (CK + WAL stress drills) | unclear |
| 38810907866 | 2026-10-15 | 53f8b8158 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 38643301357 | 2026-10-14 | f608d5943 | Run unit tests with coverage | unclear |
| 38481246634 | 2026-10-13 | f608d5943 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 38329386140 | 2026-10-13 | f608d5943 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |
| 38179442971 | 2026-10-11 | f608d5943 | Run feature-plane perf gate (Rust parity/perf drills) | unclear |

## 5. Past fixes that missed a sibling place: corrected

Source: The study report is at commit
`11772f52b` (`git show 11772f52b:docs/agent-harness/bottleneck-study-2026-12-23.md`), with its cases in
`docs/agent-harness/bottleneck-cases.json` and rater answers in `bottleneck-rater-a.jsonl` and `bottleneck-rater-b.jsonl`
(commit `8a241930b`).

- Main sample: 43 cases = 33 later fixes (S1), 2 review findings (S2), 5 retractions (S3), 3 unsolved runs (S4).
- Code M2 ("siblings missed"): **26** of 43 for rater A (Opus 5.6), **25** of 43 for rater B (Sonnet 5.6).
- **Correction:** the 25 to 26 is a count over 43 cases, not 43 past fixes. Only 33 of the 43 are fixes. Kappa on the code set was 0.62 overall.

## 6. Later defects of a known kind; old checks caught 2: confirmed

Source: `docs/agent-harness/frontier-2026-12-23/old_checks_results.md` (commit `de2f55c5e`), table "The 26 defects".

- 26 later defects. A "kin" is an earlier fix of the same kind, accepted by both judges. **15 of 26** have a kin (counted from the
  table's Kin column).
- Old checks caught **2** defects: `022451d67` and `4c4a47b7a`. Both have a kin, so **2 of the 15**.

## 7. Self-declared completions that were wrong, 4 of 15: not reproducible

- No record in the repository or history lists 15 self-declared completions. Searches of `docs/`, `agent_bench/` and
  `harness_lab/` in all history found only the earlier-analysis sentences themselves.
- Closest record: `docs/agent-harness/trajectory-reader.jsonl` (commit `05319ced1`), 16 rows, one per run of the paid
  two-arm study. Four failed runs (w05, w06, w15r, w16r) are all on ev-5 or ev-6, and seven runs have one or two unsupported
  claims in the final message. That is 4 of 16 failed runs, a different measure from "4 of 15 completions". It is not the same
  count and is not used as the number.

Missing record: the list of the 15 completions and their judgements. If that list comes from agent transcripts, it needs the
owner's decision on which run records may be read.

## 8. Run time spent waiting for commands, 78 to 86%: not reproducible yet, needs that decision

- Source: `docs/agent-harness/trajectory-study-2026-12-23.md`, section "Cost, time, people" (commit `05319ced1`).
- The study's own totals: baseline 7,608 s of 9,797 s = 77.7%, shown as 78%. Harness 9,173 s of 10,664 s = 86.0%, shown as 86%.
  The arithmetic matches the record.
- The inputs come from the per-command timings of 16 paid runs, read from logs in `~/hft_worktrees/_ab_20261222/logs/`
  (outside the repository). Those logs are agent run records. Under the rules of this task they cannot be read without the
  owner's decision. The figure is therefore **not reproduced from the repository**; the arithmetic is the only part checked.
- The two arms (baseline and harness) are the two ends of "78 to 86%". The sample is one run per task per arm (8 tasks).

## 9. Tools against no tools, 6 of 8 tasks alike: confirmed (record)

- Source: `docs/agent-harness/ab-experiment-results-2026-12-23.md` (commit `a64a1b047`), with the spec at
  `ab-experiment-spec-2026-12-22.md`.
- Without the tools (arm A): 6 of 8 solved. With the tools (arm B): 6 of 8 solved. The same two tasks (ev-5, ev-6) failed in both arms.
- The earlier note in [baseline.md](baseline.md) that this was "not found in the two study records" is superseded: the record is
  this results file. Raw logs are local (`~/hft_worktrees/_ab_20261222`, not in git); the verdict rests on the committed record.
- The study is exploratory, one run per task per arm, and the record itself says the eight tasks gave almost no room to show a gain.

## Checks not done

- Job logs of the 60 red nightly runs were not read (`gh run view --log-failed`); the names alone do not settle cause.
- Raw run logs and transcripts for items 7 and 8 were not read, by the rule of this task.
- The sibling-place classification (item 5) and the old-check table (item 6) were checked against the records as written, not re-rated.
- No test was run; item 1 is a static analysis of CI commands, and item 2 a static search.
