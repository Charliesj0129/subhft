# HFT Platform Makefile
# Unified CLI for development, testing, and CI

-include .env
export

.PHONY: dev feature-parity test test-all test-integration verify-ce3 coverage coverage-html arch-gate dependency-boundary test-assertion-check test-name-check test-quality-pattern-check test-collection-check test-hygiene-check test-file test-node shioaji-surface shioaji-surface-regen shioaji-diff shioaji-guard shioaji-watch shioaji-decision-evidence lint lint-fix format format-check typecheck check latency-gate-ci benchmark benchmark-baseline benchmark-compare start start-engine start-monitor start-maintenance stop logs swarm-start swarm-stop swarm-logs clean clean-all ci recorder-status wal-dlq-status wal-dlq-replay wal-dlq-replay-dry-run wal-manifest-tmp-cleanup drill-ck-down drill-wal-pressure drill-loader-lag wal-archive-cleanup soak-daily-report soak-weekly-report soak-canary-report deploy-drift-snapshot deploy-drift-check deploy-host-drift-check deploy-pre-sync-template release-channel-gate release-channel-promote release-readiness-check canary-snapshot canary-evaluate canary-auto reliability-monthly-pack ch-query-guard-check ch-query-guard-run ch-query-guard-suite env-vars-guard docs-contract-check feature-canary-report callback-latency-report incident-timeline history-repair research-init research-converge-tools research-clean research-audit research-audit-strict research-index research-optimize research research-run research-triage research-scaffold research-report research-fetch-paper research-search-papers research-paper-prototype research-record-paper research-summarize-paper research-check-paper-governance research-gen-synth-lob research-stamp-data-meta research-validate-data-meta research-export-l2-ticks research-validate-l2-ticks research-data-quality research-archive-sync research-hftbacktest monitor-remote experiment-gc experiment-gc-dry-run help rebuild-symbols-yaml pre-market-check post-market-check alert-test drill-recon-mismatch rollback-drill git-precheck git-postcheck git-session-check host-preflight

PY ?= uv run python
# Local runs print a summary and save the whole output; FULL=1 or CI prints everything (scripts/brief.py).
BRIEF := python3 $(dir $(abspath $(firstword $(MAKEFILE_LIST))))scripts/brief.py --

# Default target
.DEFAULT_GOAL := help

# ============================================================================
# Development
# ============================================================================

dev: ## Install dev dependencies
	uv sync --dev

feature-parity: ## Run cross-path feature parity gate (Python/hftbacktest)
	uv run python -m hft_platform.cli feature parity

# ============================================================================
# Testing
# ============================================================================

# pytest-cov combines every worker shard in a checkout. Hold the directory
# lock across the entire run so another Make target cannot erase or mix them.
COVERAGE_PYTEST := flock --nonblock --verbose . uv run pytest

# Sharded across cores (see test-unit-ci for why). -q rather than -v: with
# workers interleaving output, per-test lines arrive out of order and are more
# noise than signal — use `make test-file` / `make test-node` when you want to
# watch an individual test.
test: ## Run unit tests
	@$(BRIEF) $(COVERAGE_PYTEST) tests/unit -q --tb=short -n auto --dist worksteal

test-all: ## Run all tests (unit + integration)
	$(COVERAGE_PYTEST) tests/ -q --tb=short -n auto --dist worksteal

test-integration: ## Run integration tests only
	uv run pytest tests/integration -v --tb=short -m "not slow" --no-cov

verify-ce3: ## Verify CE3 hardening (scale-out + replay contract + outage drills)
	uv run pytest --no-cov \
		tests/integration/test_wal_loader_scale_out.py \
		tests/spec/test_replay_safety_contract.py \
		tests/integration/test_wal_outage_drills.py -q

test-collect: ## Verify all tests can be collected (no import errors)
	$(COVERAGE_PYTEST) tests/unit --collect-only -q

coverage: ## Run tests with coverage (70% minimum)
	$(COVERAGE_PYTEST) tests/unit --cov-fail-under=70 --cov-report=xml -q -n auto --dist worksteal

coverage-html: ## Generate HTML coverage report
	$(COVERAGE_PYTEST) tests/unit --cov-report=html:htmlcov
	@echo "Coverage report: htmlcov/index.html"

# ============================================================================
# Code Quality
# ============================================================================

.PHONY: conflict-marker-check
conflict-marker-check: ## Refuse unresolved merge conflict markers in source, tests and docs
	@! grep -rnE '^<<<<<<< |^=======$$|^>>>>>>> ' src tests docs --include='*.py' --include='*.md' --include='*.yaml' --include='*.yml' --include='*.toml'

arch-gate: ## Run architecture conformance gate
	$(PY) scripts/arch_conformance_gate.py

dependency-boundary: ## Enforce import-layer and protected-module contracts
	env PYTHONPATH=src uv run lint-imports --config $(CURDIR)/.importlinter

test-assertion-check: ## Check test functions have assertions
	$(PY) scripts/check_test_assertions.py --max-advisory 10

test-name-check: ## Enforce behavior-oriented test naming
	$(PY) scripts/check_test_naming.py

test-quality-pattern-check: ## Detect weak tautological test patterns
	$(PY) scripts/check_test_quality_patterns.py

test-hygiene-check: test-assertion-check test-name-check test-quality-pattern-check critical-tests-check ## Run test quality gates

test-file: ## Run one test file without repository-wide coverage gate
	@test -n "$(FILE)" || (echo "Usage: make test-file FILE=tests/unit/test_x.py" && exit 1)
	@$(BRIEF) uv run pytest --no-cov $(FILE) -q

.PHONY: test-changed
test-changed: ## Run the unit tests that import what this branch changed and mark failures that are not yours: make test-changed [FILES="src/hft_platform/x.py"]
	@tests=$$($(PY) scripts/select_tests.py $(FILES)) || exit $$?; \
	test -n "$$tests" || { echo "no unit test imports the changed files"; exit 0; }; \
	$(BRIEF) $(PY) scripts/base_failures.py -- python -m pytest --no-cov -q --tb=short -n 8 --dist worksteal $$tests

.PHONY: harness-verify
harness-verify: ## Run the checks related to this change and sort every red (docs/agent-harness/check.md)
	@$(PY) scripts/harness_check.py

.PHONY: harness-submit
harness-submit: ## Shadow judge: make harness-submit TASK=<card> (docs/agent-harness/submit.md)
	@test -n "$(TASK)" || { echo "TASK=<card id> is required"; exit 2; }
	@$(PY) scripts/harness_submit.py submit $(TASK)

test-node: ## Run one pytest node without repository-wide coverage gate
	@test -n "$(NODE)" || (echo "Usage: make test-node NODE=tests/unit/test_x.py::test_y" && exit 1)
	@$(BRIEF) uv run pytest --no-cov $(NODE) -q

# VERSIONS is overridable because the hardcoded list is why this was never
# re-run: `make shioaji-watch` prints the exact invocation for whatever is new.

shioaji-watch: ## List PyPI shioaji releases newer than the pin (exit 1 if any awaits a decision)
	$(PY) -m scripts.shioaji_api_diff watch --strict

shioaji-decision-evidence: ## Rebuild the pin-to-candidate diff each upgrade decision cites
	$(PY) -m scripts.shioaji_api_diff decision-evidence

shioaji-surface: ## Capture shioaji API surfaces across versions in throwaway /tmp venvs
	$(PY) -m scripts.shioaji_api_diff orchestrate $(if $(VERSIONS),--versions $(VERSIONS)) --jobs 5

shioaji-surface-regen: ## Recapture the CURRENTLY-installed shioaji surface into its golden
	$(PY) -m scripts.shioaji_api_diff guard-regen

shioaji-diff: ## Build machine diffs + the human runbook (docs/runbooks/shioaji-version-diff.md)
	$(PY) -m scripts.shioaji_api_diff report $(if $(VERSIONS),--versions $(VERSIONS))

shioaji-guard: ## Run only the shioaji surface regression guard (no coverage gate)
	uv run pytest --no-cov tests/unit/feed_adapter/shioaji/test_sdk_surface_golden.py -q

test-collection-check: ## Verify zero test collection errors
	$(PY) scripts/check_test_collection.py

.PHONY: diff
diff: ## Changed files with line counts, whole patch saved to a file: make diff [ARGS="origin/main..."]
	@python3 scripts/brief.py --diff $(ARGS)

.PHONY: replay
replay: ## Print recorded orders from creation to end, no broker: make replay [ARGS="--day 2026-04-08 --at 09:30 --order 7"]
	@uv run python scripts/replay_orders.py $(ARGS)

lint: ## Run ruff linter
	@$(BRIEF) uv run ruff check --output-format concise src/ tests/

lint-fix: ## Run ruff linter with auto-fix
	uv run ruff check --fix src/ tests/

format: ## Format code with ruff
	uv run ruff format src/ tests/

format-check: ## Check code formatting without changes
	@$(BRIEF) uv run ruff format --check src/ tests/

typecheck: ## Run mypy type checker
	@$(BRIEF) uv run mypy
	@$(BRIEF) uv run mypy --strict src/hft_platform/observability/metric_write.py src/hft_platform/gateway/dedup_snapshot.py src/hft_platform/execution/fill_validation.py

discipline: ## Run AST-based discipline enforcement (HFT-* rules in scripts/check_discipline.py)
	@$(BRIEF) uv run python scripts/check_discipline.py --ci
	@$(BRIEF) uv run pytest --no-cov -q -p no:cacheprovider tests/unit/test_discipline_module_metrics.py tests/unit/test_discipline_thread_loops.py

.PHONY: mutation-safety
mutation-safety: ## Nightly-style, about 2 h: mutate the safety-critical code in scripts/roadmap/unit10_safety_mutants.toml; fails on any unclassified survivor
	PYTHONDONTWRITEBYTECODE=1 uv run --no-sync python -B scripts/roadmap/unit10_safety_mutants.py $(ARGS)

discipline-strict: ## Run discipline enforcement in strict mode (warnings block too)
	uv run python scripts/check_discipline.py --ci --strict

discipline-hft: ## HFT hard-fail discipline gate (incl. HFT-P004 no-float-money)
	uv run python scripts/check_discipline.py --ci

.PHONY: float-gate
float-gate: ## Float gate for order/risk/execution/normalizer (explicit exemptions, no grep -v)
	$(PY) scripts/check_float_in_financial_paths.py

git-precheck: ## Run git precondition checks (AWG-01/03) before merge/rebase
	bash scripts/check_git_preconditions.sh --pre-merge

git-postcheck: ## Verify git state after merge/rebase (no conflict markers)
	bash scripts/check_git_preconditions.sh --post-merge

git-session-check: ## Full git hygiene check (worktrees, branches, stash, conflicts)
	bash scripts/check_git_preconditions.sh --full

.PHONY: harness-check agent-docs-check suppressions-check p0-evidence-check
agent-docs-check: ## Verify agent governing docs match the tree (paths, skill index, memory table)
	$(PY) scripts/check_agent_docs.py

suppressions-check: ## No new reasonless noqa/type-ignore in src (ratchet: scripts/suppression_baseline.json)
	$(PY) scripts/check_suppressions.py

comment-ratchet-check: ## No new '#' comment lines in Python source (ratchet: scripts/comment_baseline.json)
	$(PY) scripts/check_comment_ratchet.py

.PHONY: research-fills-check
research-fills-check: ## Detect direct midpoint fills and uncapped per-order fill estimates
	$(PY) scripts/check_research_fills.py

.PHONY: ratchet-baselines-check
ratchet-baselines-check: ## No ratchet baseline entry rises (BASE_REF=origin/main; default: merge-base of HEAD and origin/main; scripts/ratchet_baselines.toml)
	$(PY) scripts/check_ratchet_baselines.py $(if $(BASE_REF),--base-ref $(BASE_REF))

.PHONY: workflow-pipefail-check
workflow-pipefail-check: ## Every workflow run step that pipes must run with pipefail (scripts/check_workflow_pipefail.py)
	$(PY) scripts/check_workflow_pipefail.py

commit-msg-check: ## Check a commit message file: make commit-msg-check MSG=.git/COMMIT_EDITMSG
	$(PY) scripts/check_commit_msg.py $(or $(MSG),.git/COMMIT_EDITMSG)

ci-parity-check: ## Every make target CI runs on a pull request is reached by pr-ready, or allowlisted with a reason (scripts/ci_local_parity_allowlist.toml)
	$(PY) scripts/check_ci_local_parity.py

.PHONY: hotpath-profile-check
hotpath-profile-check: ## Refuse hot-path shadow/enforce in any shipped profile that cannot pair the R47 lockstep
	$(PY) scripts/check_hotpath_profiles.py

.PHONY: p0-required-tests
p0-required-tests: ## P0 tests the required_tests plugin must see run, by node id where a file is too slow to run whole
	uv run python -m pytest -p scripts.required_tests --no-cov -q -p no:cacheprovider \
		tests/unit/test_shared_admission.py tests/unit/test_admission_journal.py tests/unit/test_admission_release_adapter.py \
		tests/unit/hotpath/test_hotpath_assembly.py::test_full_journal_blocks_arming_on_initial_build_and_roll \
		tests/unit/hotpath/test_hotpath_journal.py::test_segment_header_survives_partial_writes_or_refuses_no_progress \
		tests/unit/hotpath/test_hotpath_journal.py::test_full_flag_clears_only_after_breaker_transition_is_published \
		tests/unit/test_check_coverage_domains.py tests/unit/test_coverage_writer_lock.py tests/unit/test_roadmap_07_default_assembly.py \
		tests/unit/test_required_tests.py tests/unit/test_unit01_causal_trace.py \
		tests/unit/test_unit03_snapshot_integrity.py tests/unit/test_unit03_corrupt_dedup_snapshot.py \
		tests/unit/test_bootstrap_coverage.py::TestGatewayServiceWiring::test_gateway_enabled_creates_gateway_service \
		tests/unit/test_cancel_before_deal.py tests/unit/test_auto_recovery.py tests/unit/test_p0_third_review_fixes.py tests/unit/test_p0_fourth_review_fixes.py \
		tests/unit/test_unit04_execution_boundaries.py tests/unit/test_unit04_metric_scope.py \
		tests/unit/test_admission_release_hooks.py tests/unit/test_reconciliation_latch_ends_when_books_agree.py \
		tests/unit/test_unit08_latch_integrity.py tests/unit/test_unit08_kill_switch_release.py tests/unit/test_unit08_manual_latch_generation.py \
		tests/unit/test_unit08_latch_unreadable.py tests/unit/test_unit08_unreadable_release.py \
		tests/unit/test_unit08_manual_latch_race.py tests/unit/test_unit08_kill_switch_generation.py \
		tests/unit/test_unit09_directory_sync_coalescing.py tests/unit/test_unit09_recorder_single_copy.py \
		tests/unit/test_unit10_branch_closure_execution.py tests/unit/test_unit10_branch_closure_order.py \
		tests/unit/test_unit10_branch_closure_risk.py
	uv run python -m pytest -p scripts.required_tests --no-cov -q -p no:cacheprovider \
		tests/integration/test_execution_restart_recovery.py tests/integration/test_gateway_multi_runner.py \
		tests/integration/test_order_risk_halt_pipeline.py tests/integration/test_risk_order_execution_pipeline.py
	$(PY) scripts/roadmap/unit01_causal_probe.py

.PHONY: p0-completion-check
p0-completion-check: ## Fail if the inventory has outstanding local or production targets
	$(PY) scripts/check_p0_evidence.py --require-complete

p0-evidence-check: ## Verify P0 targets, status columns and command inputs
	$(PY) scripts/check_p0_evidence.py

harness-check: migration-check env-contract-check agent-docs-check suppressions-check p0-evidence-check p0-required-tests hotpath-profile-check ci-parity-check comment-ratchet-check workflow-pipefail-check research-fills-check ## Agent harness gate: agent docs, hook behavior, gate registry contract (scripts/gates.toml), P0 evidence, CI-parity of pr-ready, comment ratchet, workflow pipefail
	tests=$$($(PY) scripts/harness_tests.py) && uv run pytest --no-cov -q -p no:cacheprovider $$tests

broad-except-audit: ## Report-only inventory of broad excepts on the hot path
	$(PY) scripts/audit_broad_except.py

workspace-gc: ## Plan (or APPLY=1: archive, verify, remove) workspace dirs: make workspace-gc TARGETS="..." ARCHIVE=<dir>
	@test -n "$(TARGETS)" || { echo "TARGETS=<dirs under ~/hft_worktrees> is required"; exit 2; }
	@test -n "$(ARCHIVE)" || { echo "ARCHIVE=<existing archive dir> is required"; exit 2; }
	$(PY) scripts/workspace_gc.py $(TARGETS) --allowed-root $(HOME)/hft_worktrees --allowed-root $(CURDIR)/.runtime/worktrees --archive-root "$(ARCHIVE)" $(if $(APPLY),--apply,)

git-bundle-backup: ## Verified git bundle backup to DEST (existing dir OUTSIDE the repo; required)
	@test -n "$(DEST)" || { echo "DEST=<existing dir outside the repo> is required"; exit 2; }
	$(PY) scripts/git_bundle_backup.py --dest "$(DEST)"

.PHONY: merge-train
merge-train: ## One merge-train pass (gh REST, not a CI gate): update the first behind auto-merge PR; REPO=OWNER/NAME, DRY_RUN=1 reports only
	$(PY) scripts/ops/merge_train.py $(if $(REPO),--repo $(REPO)) $(if $(DRY_RUN),--dry-run)

check: conflict-marker-check format-check lint typecheck discipline discipline-hft float-gate arch-gate dependency-boundary env-vars-guard latency-audit research-audit-strict test-hygiene-check harness-check ratchet-baselines-check ## Run all code quality checks: every blocking static gate of CI's lint job except the slow test-collection-check

# ============================================================================
# Benchmarks
# ============================================================================

latency-gate-ci: ## Run latency regression benchmarks (CI); --no-cov: coverage tracing inflates every sample and fails the 70% gate
	uv run pytest tests/bench/ -m bench -v --tb=short --no-cov

benchmark: ## Run benchmarks (pytest-benchmark)
	uv run pytest tests/benchmark \
		--no-cov \
		--benchmark-only \
		--benchmark-json=benchmark.json \
		-v

benchmark-baseline: ## Generate benchmark baseline for Darwin Gate
	uv run pytest tests/benchmark \
		--no-cov \
		--benchmark-only \
		--benchmark-json=tests/benchmark/.benchmark_baseline.json \
		--benchmark-min-rounds=10 \
		-v
	@echo "Baseline saved to tests/benchmark/.benchmark_baseline.json"

benchmark-compare: ## Compare current benchmarks against baseline
	uv run pytest tests/benchmark \
		--no-cov \
		--benchmark-only \
		--benchmark-json=benchmark.json \
		-v
	$(PY) scripts/benchmark_gate.py \
		--baseline tests/benchmark/.benchmark_baseline.json \
		--current benchmark.json \
		--threshold 0.10

# ============================================================================
# Docker / Services
# ============================================================================

start: ## Start services with Docker Compose (default)
	# P2-d (2026-04-27): export GIT_SHA + BUILD_TS for docker-compose build args
	HFT_GIT_SHA=$$(git rev-parse HEAD 2>/dev/null || echo unknown) \
		HFT_BUILD_TS=$$(date -u +%Y-%m-%dT%H:%M:%SZ) \
		docker compose up -d --build

start-engine: ## Start HFT engine + core infra only — single runtime (no maintenance shell)
	HFT_GIT_SHA=$$(git rev-parse HEAD 2>/dev/null || echo unknown) \
		HFT_BUILD_TS=$$(date -u +%Y-%m-%dT%H:%M:%SZ) \
		docker compose up -d --build clickhouse redis hft-engine wal-loader

start-monitor: ## Start observability stack only
	docker compose up -d prometheus grafana alertmanager node-exporter

monitor-remote: ## Start Signal Monitor TUI via SSH tunnel to remote ClickHouse
	bash scripts/run_signal_monitor.sh

start-maintenance: ## Start maintenance shell (hft-base profile, no feed runtime)
	docker compose --profile maintenance up -d hft-base

stop: ## Stop services with Docker Compose
	docker compose down

logs: ## Show hft-engine logs (Docker Compose)
	docker compose logs -f hft-engine

swarm-logs: ## Show hft-engine service logs (Swarm)
	docker service logs -f hft_hft-engine

.PHONY: verify-reproducible-build
verify-reproducible-build: ## Build HEAD's image twice, independently, and compare digests (needs Docker; takes minutes)
	$(PY) scripts/verify_reproducible_build.py $(REPRO_ARGS)

# ============================================================================
# Cleanup
# ============================================================================

clean: ## Clean build artifacts and caches
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .mypy_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	rm -rf htmlcov/ .coverage coverage.xml 2>/dev/null || true

clean-all: clean ## Clean everything

# ============================================================================
# CI Simulation
# ============================================================================

ci: conflict-marker-check format-check lint typecheck discipline float-gate dependency-boundary test-hygiene-check harness-check ratchet-baselines-check bandit coverage ## Run full CI pipeline locally
	$(MAKE) coverage-domain

.PHONY: test-unit-ci coverage-branch-gate coverage-domain coverage-markdown test-integration-ci test-clickhouse-writer-smoke
.PHONY: perf-gate-default perf-gate-recorder-io perf-gate-risk-heavy
.PHONY: benchmark-ci benchmark-darwin-gate drill-gateway-wal-hardening
.PHONY: research-feature-benchmark-matrix render-research-promotion-report security-audit
.PHONY: render-incident-timeline-json render-incident-timeline-md

# -n auto --dist worksteal: the unit suite is ~14.4k tests and was the whole CI
# critical path at ~20 min wall / 34 s setup. Sharding it across the runner's
# cores takes it to ~3 min with identical coverage (87.9%), because the work is
# CPU-bound and process-isolated. worksteal (not the default loadscheduling)
# keeps every worker busy to the end instead of leaving one shard straggling.
# pytest-cov combines the per-worker data files itself, so the branch and
# domain coverage gates below are unaffected.
test-unit-ci: ## Run unit tests in CI mode and emit coverage.xml
	$(COVERAGE_PYTEST) tests/unit -q -n auto --dist worksteal --cov=src/hft_platform --cov-report=term-missing --cov-report=xml --timeout=10 -p no:hypothesis -p no:faulthandler

CRITICAL_SHARD ?= 1/1
CRITICAL_WORKERS ?= auto

.PHONY: critical-tests-check test-critical

critical-tests-check: ## Every unit test file in a money-safety domain is critical or deferred with a reason (scripts/critical_tests.toml)
	$(PY) scripts/critical_tests.py check

# Critical tests run in a shuffled order here and in file order in the unit job, so a test that needs another first fails.
TEST_SHUFFLE_SEED ?= 1

test-critical: critical-tests-check ## Fast critical unit tests without coverage; fails closed on zero tests: make test-critical CRITICAL_SHARD=2/5 CRITICAL_WORKERS=2
	HFT_TEST_SHUFFLE_SEED=$(TEST_SHUFFLE_SEED) $(PY) scripts/critical_tests.py run --shard $(CRITICAL_SHARD) --workers $(CRITICAL_WORKERS)

coverage-branch-gate: ## Enforce minimum coverage threshold from latest unit-test run
	uv run coverage report --fail-under=70

coverage-domain: ## Enforce per-package coverage floors (risk/order/execution/gateway/recorder/alpha)
	uv run python scripts/check_coverage_domains.py --require-all coverage.xml

coverage-markdown: ## Print coverage summary in markdown-friendly text
	uv run coverage report

# Whole-system scenarios outside tests/unit and tests/integration. tests/unit/test_ci_runs_every_test_folder.py fails
# when a folder with tests is run by no target of ci.yml and has no reason there.
SCENARIO_TESTS := tests/blackbox tests/chaos tests/e2e tests/load tests/regression tests/spec tests/stress tests/system tests/test_execution_flow.py tests/test_failure_drills.py tests/test_recorder_pipeline.py tests/test_risk_order.py tests/test_strategy_sdk.py

.PHONY: test-scenarios
test-scenarios: ## Whole-system scenarios: crash, disk full, disconnect, load, contracts
	uv run pytest $(SCENARIO_TESTS) -q --tb=short -m "not slow" --no-cov -n auto --dist worksteal

test-integration-ci: test-scenarios ## Run integration tests in CI mode (excluding slow markers)
	uv run pytest tests/integration -v --tb=short -m "not slow" --no-cov

.PHONY: q-hat-check
q-hat-check: ## Re-derive the committed q_hat tables from the local raw ticks (research/data/q_hat_calibration, not in git)
	@test -d research/data/q_hat_calibration || { echo "research/data/q_hat_calibration is missing: scripts/generate_q_hat_fixtures.py rebuilds it from ClickHouse"; exit 2; }
	uv run pytest tests/integration/test_queue_calibration.py --no-cov -q

test-clickhouse-writer-smoke: ## Smoke test ClickHouse writer roundtrip path
	uv run pytest tests/system/test_clickhouse_writer.py::test_clickhouse_writer_roundtrip --no-cov -q

perf-gate-default: ## Lightweight perf regression gate for default CI profile
	uv run python tests/benchmark/perf_regression_gate.py --runs 3 --json risk_perf_gate.json

perf-gate-recorder-io: ## Nightly perf gate: recorder I/O heavy drills
	uv run python tests/benchmark/perf_regression_gate.py --runs 1 --include-recorder-io --json recorder_perf_gate.json

perf-gate-risk-heavy: ## Nightly perf gate: risk/gateway heavy drills
	uv run python tests/benchmark/perf_regression_gate.py --runs 1 --include-risk-heavy --json risk_perf_gate.json

benchmark-ci: ## Run benchmark suite and export benchmark.json for Darwin gate
	uv run pytest tests/benchmark --no-cov --benchmark-only --benchmark-json=benchmark.json -v

benchmark-darwin-gate: ## Check benchmark regressions against baseline
	$(PY) scripts/benchmark_gate.py --baseline tests/benchmark/.benchmark_baseline.json --current benchmark.json --threshold "$${DARWIN_GATE_THRESHOLD:-0.10}"

drill-gateway-wal-hardening: verify-ce3 ## Gateway/WAL hardening integration drill bundle

research-feature-benchmark-matrix: ## Research wrapper benchmark matrix artifact
	$(PY) research/tools/feature_benchmark_matrix.py --runs "$${RUNS:-1}" --out research_feature_benchmark_matrix.json

render-research-promotion-report: ## Render promotion markdown from synthetic/nightly JSON artifact
	$(PY) research/tools/render_promotion_report.py research_feature_promotion_smoke.json --out research_feature_promotion_smoke.md

render-incident-timeline-json: ## Render incident timeline JSON from nightly_trace.jsonl
	PYTHONPATH=src $(PY) scripts/render_incident_timeline.py nightly_trace.jsonl --format json --out diagnostics_timeline.json

render-incident-timeline-md: ## Render incident timeline markdown from nightly_trace.jsonl
	PYTHONPATH=src $(PY) scripts/render_incident_timeline.py nightly_trace.jsonl --format md --out diagnostics_timeline.md

PIP_AUDIT_IGNORE := PYSEC-2026-4403 PYSEC-2026-4404 PYSEC-2026-4405 PYSEC-2026-4406 CVE-2026-137940

security-audit: ## Dependency security scan with pip-audit fallback to pip check (PIP_AUDIT_IGNORE: advisories with no fixed release: orjson 3.13.0, 2026-12-13; pillow 13.0.0, 2026-12-22)
	@set -e; \
	if uv run python -c "import pip_audit" >/dev/null 2>&1; then \
		rc=0; uv run python -m pip_audit --progress-spinner off $(foreach id,$(PIP_AUDIT_IGNORE),--ignore-vuln $(id)) > audit-output.txt || rc=$$?; \
		cat audit-output.txt; exit $$rc; \
	else \
		echo "pip-audit unavailable; fallback to pip check" > audit-output.txt; \
		rc=0; uv run python -m pip check >> audit-output.txt || rc=$$?; \
		cat audit-output.txt; exit $$rc; \
	fi

.PHONY: bandit
bandit: ## Code security scan, the same command as the CI Security Scan job
	uv run bandit -r src/hft_platform/ -c pyproject.toml -ll -q
	$(PY) scripts/check_bandit_scripts.py

latency-audit: ## Validate alpha scorecards declare latency profile + pass Gate D 80% tolerance
	uv run python -m hft_platform.alpha.latency_audit --strict

.PHONY: ci-parity-check pr-ready pr-ready-skipped pr-ready-alert-rules

pr-ready-skipped: ## Print a loud SKIPPED line for every CI target pr-ready cannot run locally (scripts/ci_local_parity_allowlist.toml)
	$(PY) scripts/check_ci_local_parity.py --report-skipped

pr-ready-alert-rules: ## alert-rules-test when a Docker daemon is reachable, else a loud SKIPPED line (CI still runs it)
	@if docker info >/dev/null 2>&1; then \
		$(MAKE) --no-print-directory alert-rules-test; \
	else \
		echo "!!! SKIPPED make alert-rules-test -- no reachable Docker daemon here; CI job alert-rules still runs it"; \
	fi

# make ci plus every other make target .github/workflows/ci.yml runs on a pull request. scripts/check_ci_local_parity.py
# (ci-parity-check, part of harness-check) fails when CI gains a target this list lacks. Run it serially (no -j): the
# coverage gates read the data test-unit-ci writes. `make -k pr-ready` keeps going to show every failure CI would show.
pr-ready: ci-parity-check pr-ready-skipped ci discipline-hft latency-audit arch-gate test-collection-check research-audit-strict env-vars-guard docs-contract-check dead-config-scan dead-metrics-scan research-check security-audit test-unit-ci test-critical feature-parity coverage-branch-gate coverage-domain coverage-markdown perf-gate-default benchmark-ci latency-gate-ci test-integration-ci test-clickhouse-writer-smoke pr-ready-alert-rules ## Everything CI runs on a pull request (ci + the targets it lacks); SKIPPED lines name what cannot run here

# ============================================================================
# Failure Simulation / Drill Targets
# ============================================================================

rebuild-symbols-yaml: ## Regenerate config/symbols.yaml from current contracts cache (run after contract roll)
	@# Pool-mode engines never auto-rebuild symbols.yaml (Fix 1, 2026-05-23):
	@# the prior in-process rebuild was overwriting per-conn shards. Operators
	@# must regenerate the canonical YAML offline after each contract roll so
	@# the next pool boot partitions the fresh universe. ``--no-contracts``
	@# is intentionally NOT used — we want the live broker cache to drive
	@# month selection and drop expired derivatives.
	@#
	@# The subcommand is ``config build``, not ``symbols build``, and the input
	@# flag is ``--list``, not ``--list-path``. Both were wrong here from the
	@# start, so this target had never run: argparse rejected it with exit 2
	@# before reaching the builder. Covered by
	@# tests/unit/test_rebuild_symbols_yaml_target.py so it cannot rot silently
	@# again — an operator only reaches for this target on a contract-roll
	@# deadline, which is the worst moment to discover it does not exist.
	$(PY) -m hft_platform config build \
		--list config/symbols.list \
		--contracts config/contracts.json \
		--output config/symbols.yaml \
		--preview

pre-market-check: ## Run pre-market health checks (Docker, ClickHouse, Redis, WAL, metrics)
	$(PY) scripts/pre_market_check.py

post-market-check: ## Run post-market health checks (WAL, recorder, ClickHouse records, PnL)
	$(PY) scripts/post_market_check.py

alert-test: ## Send test alert to alertmanager and verify delivery
	$(PY) scripts/alert_test.py

# promtool is not installed on the host or the CI runner; run it from the image docker-compose.yml runs.
PROMTOOL_IMAGE ?= prom/prometheus:v3.17.0
# Every rule file config/monitoring/prometheus.yml loads (tests/unit/test_alert_rules_test_yaml.py keeps the two lists equal).
ALERT_RULE_FILES := config/monitoring/alerts/rules.yaml config/monitoring/alerts/replay_parity_alert.yml config/monitoring/alerts/slo_recording_rules.yaml

# Every promtool unit-test file; one file per area so tests can be added without editing a shared file.
ALERT_TEST_FILES := $(sort $(wildcard config/monitoring/alerts/*_test.yaml))

.PHONY: alert-rules-test
alert-rules-test: ## Run promtool check rules and test rules on config/monitoring/alerts in Docker (Prometheus v3.17.0)
	docker run --rm --entrypoint promtool -v "$(CURDIR):/w:ro" -w /w $(PROMTOOL_IMAGE) check rules $(ALERT_RULE_FILES)
	docker run --rm --entrypoint promtool -v "$(CURDIR):/w:ro" -w /w $(PROMTOOL_IMAGE) test rules $(ALERT_TEST_FILES)

drill-recon-mismatch: ## Run reconciliation mismatch drill (integration test)
	uv run pytest tests/integration/test_recon_mismatch_drill.py -v --no-cov

recorder-status: ## Show recorder WAL backlog and ClickHouse status
	uv run hft recorder status

wal-dlq-status: ## Show WAL DLQ status (count/bytes/age) and write artifacts
	$(PY) scripts/wal_dlq_ops.py status --wal-dir "$${WAL_DIR:-.wal}" --archive-dir "$${WAL_ARCHIVE_DIR:-.wal/archive}" --output-dir outputs/wal_dlq $(if $(filter 1,$(WAL_ALLOW_WARN)),--allow-warn-exit-zero,)

wal-dlq-replay: ## Replay WAL DLQ files into ClickHouse (live)
	$(PY) scripts/wal_dlq_ops.py replay --wal-dir "$${WAL_DIR:-.wal}" --archive-dir "$${WAL_ARCHIVE_DIR:-.wal/archive}" --ch-host "$${CH_HOST:-$${HFT_CLICKHOUSE_HOST:-clickhouse}}" --ch-port "$${CH_PORT:-$${HFT_CLICKHOUSE_PORT:-9000}}" --output-dir outputs/wal_dlq $(if $(MAX_FILES),--max-files "$(MAX_FILES)",)

wal-dlq-replay-dry-run: ## Dry-run WAL DLQ replay (no insert/move)
	$(PY) scripts/wal_dlq_ops.py replay --wal-dir "$${WAL_DIR:-.wal}" --archive-dir "$${WAL_ARCHIVE_DIR:-.wal/archive}" --ch-host "$${CH_HOST:-$${HFT_CLICKHOUSE_HOST:-clickhouse}}" --ch-port "$${CH_PORT:-$${HFT_CLICKHOUSE_PORT:-9000}}" --output-dir outputs/wal_dlq --dry-run --allow-warn-exit-zero $(if $(MAX_FILES),--max-files "$(MAX_FILES)",)

wal-manifest-tmp-cleanup: ## Cleanup orphan WAL *.tmp files (manifest temp leftovers)
	$(PY) scripts/wal_dlq_ops.py cleanup-tmp --wal-dir "$${WAL_DIR:-.wal}" --archive-dir "$${WAL_ARCHIVE_DIR:-.wal/archive}" --output-dir outputs/wal_dlq --min-age-seconds "$${MIN_AGE_SECONDS:-300}" $(if $(filter 1,$(DRY_RUN)),--dry-run,)

drill-ck-down: ## Drill: stop ClickHouse for 30s then restart (tests WAL fallback)
	@echo "Stopping ClickHouse for 30s to test WAL fallback..."
	docker compose stop clickhouse
	sleep 30
	docker compose start clickhouse
	@echo "ClickHouse restarted. Check WAL drain with: make recorder-status"

drill-wal-pressure: ## Drill: simulate disk pressure circuit breaker
	@echo "Simulating disk pressure (HFT_WAL_DISK_MIN_MB=999999)..."
	HFT_WAL_DISK_MIN_MB=999999 uv run hft recorder status

drill-loader-lag: ## Drill: show WAL backlog info and instructions for lag simulation
	@echo "WAL Loader Lag Drill:"
	@echo "  1. Stop ClickHouse: docker compose stop clickhouse"
	@echo "  2. Generate load:   uv run hft run sim (let it produce WAL files)"
	@echo "  3. Check backlog:   make recorder-status"
	@echo "  4. Restore:         docker compose start clickhouse"
	@echo ""
	uv run hft recorder status

rollback-drill: ## Drill: simulate rollback procedure and verify health restoration
	@echo "=== Rollback Drill ==="
	$(PY) scripts/rollback_drill.py

WAL_ARCHIVE_DIR ?= .wal/archive
WAL_KEEP_DAYS   ?= 7

wal-archive-cleanup: ## Delete WAL archive files older than WAL_KEEP_DAYS (default 7). Prompts for confirmation.
	@echo "=== WAL archive cleanup: keeping last $(WAL_KEEP_DAYS) days ==="
	@echo "Archive dir: $(WAL_ARCHIVE_DIR)"
	@echo ""
	@if [ ! -d "$(WAL_ARCHIVE_DIR)" ]; then \
		echo "Directory $(WAL_ARCHIVE_DIR) does not exist — nothing to clean."; \
		exit 0; \
	fi
	@echo "Files to be deleted:"
	@find $(WAL_ARCHIVE_DIR) -name "*.wal" -mtime +$(WAL_KEEP_DAYS) -print || true
	@echo ""
	@read -p "Confirm delete? [y/N] " confirm; \
	if [ "$$confirm" = "y" ] || [ "$$confirm" = "Y" ]; then \
		find $(WAL_ARCHIVE_DIR) -name "*.wal" -mtime +$(WAL_KEEP_DAYS) -delete; \
		echo "Done. Remaining files:"; \
		find $(WAL_ARCHIVE_DIR) -name "*.wal" | wc -l; \
	else \
		echo "Aborted — no files deleted."; \
	fi

soak-daily-report: ## Generate daily soak acceptance report from local deployment
	$(PY) scripts/soak_acceptance.py daily --project-root . --prom-url http://localhost:9091 --output-dir outputs/soak_reports --allow-warn-exit-zero

soak-weekly-report: ## Generate weekly soak summary from latest 7 daily reports
	$(PY) scripts/soak_acceptance.py weekly --project-root . --prom-url http://localhost:9091 --output-dir outputs/soak_reports

soak-canary-report: ## Evaluate feed canary thresholds from recent daily soak reports
	$(PY) scripts/soak_acceptance.py canary --project-root . --prom-url http://localhost:9091 --output-dir outputs/soak_reports --window-days 10 --min-trading-days 5 --min-first-quote-pass-ratio 1.0 --max-reconnect-failure-ratio 0.2 --max-watchdog-callback-reregister 120 --allow-warn-exit-zero

host-preflight: ## Read-only egress + nftables preflight ON the production host (required before and after a deploy; exit 0 ok / 1 fail / 2 could not check)
	ssh theshow 'python3 -' < scripts/ops/host_preflight.py

deploy-drift-snapshot: ## Create deployment drift baseline snapshot (outputs/deploy_guard/snapshots)
	$(PY) scripts/deploy_drift_guard.py snapshot --project-root . --output-dir outputs/deploy_guard --label baseline

deploy-drift-check: ## Compare current deployment state against BASELINE snapshot
	@if [ -z "$(BASELINE)" ]; then \
		echo "Usage: make deploy-drift-check BASELINE=outputs/deploy_guard/snapshots/<file>.json"; \
		exit 2; \
	fi
	$(PY) scripts/deploy_drift_guard.py check --project-root . --output-dir outputs/deploy_guard --baseline "$(BASELINE)"

deploy-host-drift-check: ## Read-only: compare THESHOW with COMMIT (default origin/main) over ssh; JSON on stdout, exit 1 drift, 2 unknown
	$(PY) scripts/deploy_drift_guard.py host-check --project-root . --output-dir outputs/deploy_guard --commit "$(or $(COMMIT),origin/main)"

deploy-pre-sync-template: ## Generate pre-sync artifact bundle (snapshot + backup + rollback template)
	@if [ -z "$(CHANGE_ID)" ]; then \
		echo "Usage: make deploy-pre-sync-template CHANGE_ID=CHG-YYYYMMDD-XX"; \
		exit 2; \
	fi
	$(PY) scripts/deploy_drift_guard.py prepare --project-root . --output-dir outputs/deploy_guard --change-id "$(CHANGE_ID)"

release-channel-gate: ## Evaluate canary->stable release gate using latest canary/drift/pre-sync artifacts
	@if [ -z "$(CHANGE_ID)" ]; then \
		echo "Usage: make release-channel-gate CHANGE_ID=CHG-YYYYMMDD-XX"; \
		exit 2; \
	fi
	$(PY) scripts/release_channel_guard.py gate --project-root . --output-dir outputs/deploy_guard --soak-dir outputs/soak_reports --change-id "$(CHANGE_ID)" --min-trading-days 5 --max-report-age-hours 72

release-channel-promote: ## Apply stable promotion record when release gate passes
	@if [ -z "$(CHANGE_ID)" ]; then \
		echo "Usage: make release-channel-promote CHANGE_ID=CHG-YYYYMMDD-XX [ACTOR=ops]"; \
		exit 2; \
	fi
	$(PY) scripts/release_channel_guard.py promote --project-root . --output-dir outputs/deploy_guard --soak-dir outputs/soak_reports --change-id "$(CHANGE_ID)" --min-trading-days 5 --max-report-age-hours 72 --actor "$${ACTOR:-ops}" --apply

canary-snapshot: ## Capture pre-deploy canary baseline metrics from Prometheus
	$(PY) scripts/code_canary_gate.py snapshot --output outputs/deploy_guard/canary/baseline.json

canary-evaluate: ## Evaluate post-deploy metrics against canary baseline
	$(PY) scripts/code_canary_gate.py evaluate --baseline outputs/deploy_guard/canary/baseline.json

canary-auto: ## One-shot canary gate: snapshot + wait 5min + evaluate
	$(PY) scripts/code_canary_gate.py auto --window-s 300


reliability-monthly-pack: ## Generate monthly reliability review pack (soak/backlog/drift/disk/drill/query-guard/feature-canary/callback-latency)
	$(PY) scripts/reliability_review_pack.py --project-root . --soak-dir outputs/soak_reports --deploy-dir outputs/deploy_guard --query-guard-dir outputs/query_guard --feature-canary-dir outputs/feature_canary --callback-latency-dir outputs/callback_latency --output-dir outputs/reliability/monthly --month "$${MONTH:-$(shell date +%Y-%m)}" --disk-path . --disk-path .wal --min-query-guard-runs "$${QUERY_GUARD_MIN_RUNS:-1}" --min-query-guard-suite-runs "$${QUERY_GUARD_MIN_SUITE_RUNS:-1}" --min-feature-canary-runs "$${FEATURE_CANARY_MIN_RUNS:-1}" --min-callback-latency-runs "$${CALLBACK_LATENCY_MIN_RUNS:-1}" $(if $(filter 1,$(RUN_DRILL)),--run-drill-suite,) --allow-warn-exit-zero

ch-query-guard-check: ## Guard-check ClickHouse SQL (read-only + full-scan policy)
	@if [ -z "$(QUERY)" ] && [ -z "$(QUERY_FILE)" ]; then \
		echo "Usage: make ch-query-guard-check QUERY='SELECT ...' [ALLOW_FULL_SCAN=1]"; \
		echo "   or: make ch-query-guard-check QUERY_FILE=path/to/query.sql [ALLOW_FULL_SCAN=1]"; \
		exit 2; \
	fi
	$(PY) scripts/ch_query_guard.py check \
		$(if $(QUERY),--query "$(QUERY)",--query-file "$(QUERY_FILE)") \
		--output-dir outputs/query_guard \
		$(if $(filter 1,$(ALLOW_FULL_SCAN)),--allow-full-scan,) \
		--allow-warn-exit-zero

ch-query-guard-run: ## Execute guarded ClickHouse SQL with memory/time/result limits
	@if [ -z "$(QUERY)" ] && [ -z "$(QUERY_FILE)" ]; then \
		echo "Usage: make ch-query-guard-run QUERY='SELECT ... LIMIT 100' [ALLOW_WARN_EXEC=1]"; \
		echo "   or: make ch-query-guard-run QUERY_FILE=path/to/query.sql [ALLOW_WARN_EXEC=1]"; \
		exit 2; \
	fi
	$(PY) scripts/ch_query_guard.py run \
		$(if $(QUERY),--query "$(QUERY)",--query-file "$(QUERY_FILE)") \
		--output-dir outputs/query_guard \
		$(if $(filter 1,$(ALLOW_FULL_SCAN)),--allow-full-scan,) \
		$(if $(filter 1,$(ALLOW_WARN_EXEC)),--allow-warn-execute,)

ch-query-guard-suite: ## Run baseline guarded ClickHouse query suite for periodic evidence generation
	$(PY) scripts/ch_query_guard_suite.py \
		--profile config/monitoring/query_guard_suite_baseline.json \
		--output-dir outputs/query_guard \
		--container "$${CH_CONTAINER:-clickhouse}" \
		--host "$${CH_HOST:-localhost}" \
		--port "$${CH_PORT:-9000}" \
		--user "$${CH_USER:-default}" \
		--timeout-s "$${CH_QUERY_TIMEOUT_S:-60}"

env-vars-guard: ## Verify runbook HFT_* vars are documented in env-vars reference; also REPORTS code<->reference drift (STRICT_DIRECTIONS=1 fails on it)
	$(PY) scripts/env_var_reference_guard.py --project-root . --output-dir outputs/env_var_guard $(if $(filter 1,$(STRICT_DIRECTIONS)),--strict-directions,)

migration-check: ## Apply ClickHouse migrations to an in-memory schema model and report lost columns, TTL and types
	$(PY) scripts/check_migrations.py $(if $(COLUMNS_TSV),--columns-tsv $(COLUMNS_TSV))

env-contract-check: ## Every variable a service reads is classified, and compose provides the required ones (names only; HOST_NAMES=<file>)
	$(PY) scripts/check_env_contract.py $(if $(HOST_NAMES),--host-names $(HOST_NAMES))

config-removal-check: ## List what the tree removes from the deployed config (BASE=<deployed commit>) and fail if a component loses its data
	$(PY) scripts/check_config_removals.py $(if $(BASE),--base $(BASE))

docs-contract-check: ## Report doc claims the code/config do not back (hft commands, make targets, metrics, paths); STRICT=1 fails on any
	$(PY) scripts/docs_contract_check.py --root . --output-dir outputs/docs_contract $(if $(filter 1,$(STRICT)),--strict,)

feature-canary-report: ## Evaluate feature shadow/canary guardrails from Prometheus and emit report
	$(PY) scripts/feature_canary_guard.py --prom-url "$${PROM_URL:-http://localhost:9091}" --window "$${WINDOW:-1h}" --output-dir outputs/feature_canary $(if $(filter 1,$(ALLOW_WARN)),--allow-warn-exit-zero,)

callback-latency-report: ## Evaluate Shioaji callback ingress latency/queue/parser guardrails from Prometheus
	$(PY) scripts/callback_latency_guard.py --prom-url "$${PROM_URL:-http://localhost:9091}" --window "$${WINDOW:-30m}" --output-dir outputs/callback_latency $(if $(filter 1,$(ALLOW_WARN)),--allow-warn-exit-zero,)

incident-timeline: ## Render incident timeline artifact from decision trace JSONL
	@if [ -z "$(TRACE_FILE)" ]; then \
		echo "Usage: make incident-timeline TRACE_FILE=outputs/decision_traces/<day>.jsonl [TRACE_ID=topic:seq] [FORMAT=md|json] [OUT=path]"; \
		exit 2; \
	fi
	PYTHONPATH=src $(PY) scripts/render_incident_timeline.py "$(TRACE_FILE)" $(if $(TRACE_ID),--trace-id "$(TRACE_ID)",) --format "$${FORMAT:-md}" --out "$${OUT:-outputs/incidents/timeline.$${FORMAT:-md}}"

.PHONY: dead-config-scan dead-metrics-scan critical-metrics-check
dead-config-scan: ## Report config keys nothing reads, config files nothing loads, Prometheus rule files that never run; STRICT=1 fails on any
	$(PY) scripts/dead_config_scan.py --root . --output-dir outputs/dead_scan $(if $(filter 1,$(STRICT)),--strict,)

dead-metrics-scan: ## Report registry metrics nothing updates and the alerts that depend on them; STRICT=1 fails on any but the informational dynamic-only rows
	$(PY) scripts/dead_metrics_scan.py --root . --output-dir outputs/dead_scan $(if $(filter 1,$(STRICT)),--strict,)

critical-metrics-check: ## Check config/monitoring/critical_metrics.yaml: each critical metric has a producer, is exposed on a scraped endpoint, is consumed and (DRIVE=1) is written by its driver test; STRICT=1 fails on any violation
	$(PY) scripts/critical_metrics_check.py --root . --output-dir outputs/dead_scan $(if $(filter 1,$(STRICT)),--strict,) $(if $(filter 1,$(DRIVE)),--drive,)

history-repair: ## Repair fragmented historical parquet exports and resample to complete OHLCV
	@if [ -z "$(INPUTS)" ] || [ -z "$(OUT)" ]; then \
		echo "Usage: make history-repair INPUTS='data/a.parquet data/b.parquet.part' OUT=outputs/history/repaired.parquet [ARGS='--target-ms 1000 --report-out outputs/history/repaired_report.json']"; \
		exit 2; \
	fi
	$(PY) scripts/repair_history_resample.py $(foreach f,$(INPUTS),--input $(f)) --out "$(OUT)" $(ARGS)

# ============================================================================
# Research Factory
# ============================================================================

research-audit: ## Audit research pipeline contract and write report
	$(PY) -m research.factory audit

research-audit-strict: ## Strict audit (--fail-on-warning) for CI compatibility
	$(PY) -m research.factory audit --fail-on-warning

research-audit-lifecycle: ## Cross-check alpha lifecycle drift across manifest/ledger/cluster/paper_index
	$(PY) -m research.tools.lifecycle_audit

.PHONY: research-check
research-check: ## Research gate: bug-class ruff + research and alpha tests with their own coverage floor
	$(PY) scripts/research_check.py $(ARGS)

.PHONY: research-spec-check
research-spec-check: ## Validate every candidate spec.yaml against the goal-§3 schema
	$(PY) -m hft_platform.alpha.spec_check --all

.PHONY: research-similar-hint
research-similar-hint: ## Hint which KILLED manifests resemble a candidate (report-only, never a verdict): ALPHA=<alpha_id> | MANIFEST=<path> | HYPOTHESIS="<text>"
	$(PY) scripts/similar_mechanism_hint.py $(if $(ALPHA),--alpha-id $(ALPHA),) $(if $(MANIFEST),--manifest $(MANIFEST),) $(if $(HYPOTHESIS),--hypothesis "$(HYPOTHESIS)",)

research-index: ## Build machine-readable research pipeline index
	$(PY) -m research.factory index

research: ## Official single entrance: strict pipeline with factory audit preflight
	@if [ -z "$(ALPHA)" ] || [ -z "$(OWNER)" ] || [ -z "$(DATA)" ]; then \
		echo "Usage: make research ALPHA=<alpha_id> OWNER=<owner> DATA='<path1.npy [path2.npy ...]' [ARGS='--min-sharpe-oos-gate-d 1.2']"; \
		exit 2; \
	fi
	$(PY) -m hft_platform alpha pipeline run --alpha-id "$(ALPHA)" --owner "$(OWNER)" --data $(DATA) $(ARGS)

research-run: research ## Backward-compatible alias of `make research`

research-triage: ## Internal debug flow (requires HFT_RESEARCH_ALLOW_TRIAGE=1)
	@if [ "$$HFT_RESEARCH_ALLOW_TRIAGE" != "1" ]; then \
		echo "research-triage is disabled by default. Export HFT_RESEARCH_ALLOW_TRIAGE=1 to continue."; \
		exit 2; \
	fi
	@if [ -z "$(ALPHA)" ] || [ -z "$(OWNER)" ] || [ -z "$(DATA)" ]; then \
		echo "Usage: make research-triage ALPHA=<alpha_id> OWNER=<owner> DATA='<path1.npy [path2.npy ...]' [ARGS='--skip-gate-b-tests --no-promote --allow-gate-fail']"; \
		exit 2; \
	fi
	$(PY) -m hft_platform alpha pipeline triage --alpha-id "$(ALPHA)" --owner "$(OWNER)" --data $(DATA) $(ARGS)

research-scaffold: ## Scaffold a new governed alpha package under research/alphas/
	@if [ -z "$(ALPHA)" ]; then \
		echo "Usage: make research-scaffold ALPHA=<alpha_id> [ARGS='--paper ref --complexity O1']"; \
		exit 2; \
	fi
	$(PY) -m research scaffold $(ALPHA) $(ARGS)

research-report: ## Render markdown from a promotion/validation JSON artifact
	@if [ -z "$(INPUT)" ]; then \
		echo "Usage: make research-report INPUT=<promotion_or_validation.json> [ARGS='--out report.md']"; \
		exit 2; \
	fi
	$(PY) research/tools/render_promotion_report.py "$(INPUT)" $(ARGS)

research-fetch-paper: ## Fetch and index an arxiv paper (e.g. make research-fetch-paper ARXIV=2408.03594)
	@if [ -z "$(ARXIV)" ]; then \
		echo "Usage: make research-fetch-paper ARXIV=<arxiv_id>"; \
		exit 2; \
	fi
	$(PY) -m research fetch-paper "$(ARXIV)" $(ARGS)

research-search-papers: ## Search arxiv papers (e.g. make research-search-papers QUERY=\"order flow imbalance\")
	@if [ -z "$(QUERY)" ]; then \
		echo "Usage: make research-search-papers QUERY=\"<search terms>\""; \
		exit 2; \
	fi
	$(PY) -m research search-papers "$(QUERY)" $(ARGS)

research-paper-prototype: ## Scaffold prototype directly from paper ref in paper_index
	@if [ -z "$(PAPER_REF)" ]; then \
		echo "Usage: make research-paper-prototype PAPER_REF=<ref|arxiv_id> [ARGS='--alpha-id my_alpha --complexity O1']"; \
		exit 2; \
	fi
	$(PY) -m research paper-to-prototype "$(PAPER_REF)" $(ARGS)

research-record-paper: ## Record one paper-trade session
	@if [ -z "$(ALPHA)" ]; then \
		echo "Usage: make research-record-paper ALPHA=<alpha_id> [ARGS='--trading-day 2026-02-28 --fills 20 --pnl-bps 4.2']"; \
		exit 2; \
	fi
	$(PY) -m research record-paper --alpha-id "$(ALPHA)" $(ARGS)

research-summarize-paper: ## Summarize paper-trade sessions for one alpha
	@if [ -z "$(ALPHA)" ]; then \
		echo "Usage: make research-summarize-paper ALPHA=<alpha_id> [ARGS='--out outputs/paper_summary.json']"; \
		exit 2; \
	fi
	$(PY) -m research summarize-paper --alpha-id "$(ALPHA)" $(ARGS)

research-check-paper-governance: ## Check Gate-E paper-trade governance readiness
	@if [ -z "$(ALPHA)" ]; then \
		echo "Usage: make research-check-paper-governance ALPHA=<alpha_id> [ARGS='--strict --out outputs/paper_governance.json']"; \
		exit 2; \
	fi
	$(PY) -m research check-paper-governance --alpha-id "$(ALPHA)" $(ARGS)

research-gen-synth-lob: ## Generate synthetic LOB dataset + metadata sidecar
	@if [ -z "$(OUT)" ]; then \
		echo "Usage: make research-gen-synth-lob OUT=research/data/processed/<name>.npy [ARGS='--version v2 --rng-seed 42 --symbols TXF,MXF --split train']"; \
		exit 2; \
	fi
	$(PY) research/tools/synth_lob_gen.py --out "$(OUT)" $(ARGS)

research-stamp-data-meta: ## Create data metadata sidecar for dataset
	@if [ -z "$(DATA_PATH)" ]; then \
		echo "Usage: make research-stamp-data-meta DATA_PATH=<path.npy|path.npz> [ARGS='--source-type real --owner charlie --symbols 2330']"; \
		exit 2; \
	fi
	$(PY) -m research stamp-data-meta "$(DATA_PATH)" $(ARGS)

research-validate-data-meta: ## Validate data metadata sidecar for dataset
	@if [ -z "$(DATA_PATH)" ]; then \
		echo "Usage: make research-validate-data-meta DATA_PATH=<path.npy|path.npz> [ARGS='--meta <meta.json>']"; \
		exit 2; \
	fi
	$(PY) -m research validate-data-meta "$(DATA_PATH)" $(ARGS)

research-export-l2-ticks: ## Export canonical ClickHouse L2 hftbacktest NPZ plus tick NPY
	@if [ -z "$(SYMBOLS)" ] || [ -z "$(DATE_FROM)" ] || [ -z "$(DATE_TO)" ]; then \
		echo "Usage: make research-export-l2-ticks SYMBOLS=TMFD6 DATE_FROM=2026-03-19 DATE_TO=2026-03-19 [ARGS='--host localhost --owner research']"; \
		exit 2; \
	fi
	$(PY) -m research data-pipeline export-l2-ticks --symbols "$(SYMBOLS)" --date-from "$(DATE_FROM)" --date-to "$(DATE_TO)" $(ARGS)

research-data-quality: ## Audit raw ClickHouse market-data quality (advisory; writes JSON+MD report)
	@if [ -z "$(DATE_FROM)" ] || [ -z "$(DATE_TO)" ]; then \
		echo "Usage: make research-data-quality DATE_FROM=2026-01-26 DATE_TO=2026-08-04 [ARGS='--fail-on error']"; \
		exit 2; \
	fi
	$(PY) -m research data-pipeline quality --date-from "$(DATE_FROM)" --date-to "$(DATE_TO)" $(ARGS)

research-archive-sync: ## Report (dry-run) the local market-data archive against the upstream host
	$(PY) scripts/sync_market_data_archive.py --emit-inventory research/reports/data_quality/theshow_inventory.json $(ARGS)

research-validate-l2-ticks: ## Validate canonical L2 hftbacktest NPZ contract
	@if [ -z "$(DATA_PATH)" ]; then \
		echo "Usage: make research-validate-l2-ticks DATA_PATH=research/data/raw/tmfd6/TMFD6_2026-03-19_l2.hftbt.npz"; \
		exit 2; \
	fi
	$(PY) -m research data-pipeline validate --path "$(DATA_PATH)"

research-hftbacktest: ## Run HftNativeRunner (hftbacktest taker path) on one or more data files
	@if [ -z "$(ALPHA)" ] || [ -z "$(DATA_PATH)" ]; then \
		echo "Usage: make research-hftbacktest ALPHA=<alpha_id> DATA_PATH=<file.npy|*.hftbt.npz> [ARGS='--out summary.json']"; \
		exit 2; \
	fi
	$(PY) -m research.backtest.hft_native_runner --alpha "$(ALPHA)" --data $(DATA_PATH) $(ARGS)


research-batch-correlation: ## Batch compute pool correlations across all alpha scorecards
	$(PY) -m hft_platform alpha batch-correlation $(ARGS)

research-paper-trade-batch: ## Batch paper-trade session management (discover/record)
	$(PY) -m hft_platform alpha paper-trade-batch $(ARGS)

research-promote-batch: ## Batch run promotion pipeline across alphas (dry-run by default)
	$(PY) -m hft_platform alpha promote-batch $(ARGS)

research-batch-search: ## Batch search arXiv papers (QUERIES="query1;query2;query3")
	@if [ -z "$$QUERIES" ]; then \
		echo "Usage: make research-batch-search QUERIES=\"order flow imbalance;market microstructure\""; \
		exit 2; \
	fi
	@# QUERIES is read from the environment, never pasted into shell code, so quotes in it are data.
	@# Split on ';', trim spaces and one pair of surrounding quotes per query, drop empty ones.
	@set -f; IFS=';'; set -- $$QUERIES; unset IFS; \
	for q do shift; \
		q=$$(printf '%s' "$$q" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$$//' -e "s/^'\(.*\)'$$/\1/" -e 's/^"\(.*\)"$$/\1/'); \
		[ -n "$$q" ] && set -- "$$@" "$$q"; \
	done; \
	if [ $$# -eq 0 ]; then echo "research-batch-search: QUERIES has no non-empty query" >&2; exit 2; fi; \
	$(PY) -m research batch-search "$$@" $(ARGS)

research-hypothesis-ingest: ## Ingest hypotheses from paper index into queue
	$(PY) -m research hypothesis-queue ingest $(ARGS)

research-hypothesis-top: ## Show top-N pending hypotheses (default N=5)
	$(PY) -m research hypothesis-queue top $(ARGS)

research-auto-scaffold: ## Auto-scaffold top-N alpha packages from hypothesis queue
	$(PY) -m research auto-scaffold $(ARGS)

experiment-gc: ## Dry-run GC of experiment array payloads (APPLY=1 deletes *.npy/*.npz >90d; metadata always kept)
	uv run python scripts/experiment_gc.py $(if $(filter 1,$(APPLY)),--apply,)

experiment-gc-dry-run: ## Dry-run experiment GC (print what would be deleted)
	uv run python scripts/experiment_gc.py --dry-run

hotpath-profile: ## Profile per-stage latency: normalizer → LOB → feature → strategy → risk (10k iterations)
	uv run python scripts/latency/hotpath_profile_matrix.py

quarterly-health-check: ## Run quarterly infrastructure health check
	uv run python scripts/quarterly_health_check.py

# ============================================================================
# Loop_v1 — Stabilization (L11)
# ============================================================================

# Daily live-vs-replay diff. Defaults to today; override with SESSION=YYYY-MM-DD.
# FIXTURE must be supplied (or pass SKIP_REPLAY=1 to re-export from existing report).
# PHASE controls the phase label (sim|shadow|live); used by replay_parity_alert.yml.
SESSION ?= $(shell date +%F)
PHASE ?= $(or $(HFT_STABILIZATION_PHASE),sim)
FIXTURE ?=
SKIP_REPLAY ?=

daily-replay-diff: ## Run daily replay parity diff and export Prometheus textfile metrics
	@if [ -z "$(FIXTURE)" ] && [ -z "$(SKIP_REPLAY)" ]; then \
		echo "ERROR: FIXTURE=<path> required (or SKIP_REPLAY=1 to re-export existing report.json)"; \
		exit 1; \
	fi
	uv run python scripts/ops/daily_replay_diff.py \
		--session $(SESSION) \
		--phase $(PHASE) \
		$(if $(FIXTURE),--fixture $(FIXTURE),) \
		$(if $(SKIP_REPLAY),--skip-replay,) \
		$(EXTRA_ARGS)

# ============================================================================
# Help
# ============================================================================

help: ## Show this help message
	@echo "HFT Platform Development Commands"
	@echo ""
	@echo "Usage: make [target]"
	@echo ""
	@grep -E '^[a-zA-Z0-9_.-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'
