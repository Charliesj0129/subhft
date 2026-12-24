# scripts/

Ops and CI-gate tooling. Entries are wired into the `Makefile`
(`make -n <target>` shows the exact invocation), CI workflows, git hooks or
`docs/runbooks/`. **Paths in this directory are referenced from those places;
rename or move a script only together with every reference**
(`git grep -F scripts/<name>`).

A one-off or migration script is deleted once it has run; git history keeps it
(`docs/outputs_and_artifacts.md`).

Python code that belongs to the platform runtime lives in `src/hft_platform/`,
not here. Research tooling lives in `research/`.

## Quality and governance gates

[`gates.toml`](gates.toml) is the register: each gate, the make target that runs it and where it is enforced. The
`check_*.py`, `*_guard.py`, `dead_*_scan.py` and `*_ratchet` files, with their `*.toml`, `*.json` and `*.yaml`
baselines, belong to it. Each script's docstring says what it checks.
`check_discipline.py` is protected: do not edit it casually.

`workspace_gc.py` retires merged worktrees and `git_bundle_backup.py` backs them up first.

## Release, deploy and canary

| Script | Purpose |
|---|---|
| `release_channel_guard.py` | Canary-to-stable gating |
| `auto_release_orchestrator.py` | Canary release orchestrator, evaluates promotion readiness on merge |
| `code_canary_gate.py`, `feature_canary_guard.py`, `callback_latency_guard.py` | Post-deploy metric comparison and Prometheus-based guards |
| `deploy_drift_guard.py` | Deployment drift checker and pre-sync artifact helper |
| `rollback_drill.py` | Verifies the rollback procedure works |
| `soak_acceptance.py` | Daily, weekly and canary soak acceptance reports |
| `ops/generate_locked_compose.py` | Generates the locked production compose file |
| `ops/host_preflight.py` | Read-only host preflight (container egress + nftables flush hazard), run on the host via `make host-preflight` |

## Daily / periodic operations

| Script | Purpose |
|---|---|
| `pre_market_check.py`, `post_market_check.py` | Pre-market health check and post-market daily check |
| `daily_reconcile.py` | Post-market 3-way PnL/position reconciliation |
| `shadow_daily_report.py`, `weekly_summary.py`, `quarterly_health_check.py`, `reliability_review_pack.py` | Daily, weekly, quarterly and monthly reports |
| `monitor_runtime_health.py`, `run_signal_monitor.sh`, `alert_test.py` | Runtime monitoring and alert-path test |
| `_notify.sh` | Shared Telegram notification helper for the shell scripts |
| `host_preflight.sh`, `host_health_report.sh`, `host_security_update.sh`, `secret_age_check.sh`, `smart_check.sh`, `validate_env.sh` | Host baseline, health, security and `.env` checks |

## Data, ClickHouse and WAL

| Script | Purpose |
|---|---|
| `clickhouse_backup.sh`, `clickhouse_restore.sh`, `clickhouse_restore_verify.sh` | Backup, disaster-recovery restore, restore verification |
| `ch_query_guard.py`, `ch_query_guard_suite.py` | ClickHouse query guard and batch baseline runner |
| `wal_dlq_ops.py`, `wal-replay-drill.sh` | WAL DLQ status/replay and the replay drill |
| `backfill_historical_ticks.py`, `sync_market_data_archive.py`, `refresh_options_symbols.py`, `repair_history_resample.py` | Data backfill, archive sync, symbol refresh, history repair |
| `research_data_rotate.sh`, `experiment_gc.py` | Research data tier rotation and experiment artifact GC |
| `render_incident_timeline.py`, `run-chaos-drill.sh`, `reconnect-burn-in-report.sh` | Incident timeline rendering, chaos drill, reconnect burn-in report |

## Test fixture generators

`generate_q_hat_fixtures.py` and `generate_slice_d_signal_corpus.py` rebuild fixtures the test suite reads.

## Sub-packages

| Directory | Purpose |
|---|---|
| `shioaji_api_diff/` | SDK surface capture/diff/classify tooling behind `make shioaji-diff`, `shioaji-watch`, `shioaji-surface-regen` |
| `latency/` | Latency probes and hot-path profiling |
| `roadmap/` | P0 evidence probes cited by `docs/roadmap/p0/` |
| `ci/`, `py314t/` | Helpers for CI benchmark scope and the free-threaded image |
| `ops/` | Production-host maintenance and audit helpers |
