# P0 unit 05: Position Store / Accounting

The two status columns describe the scope actually measured. Kernel/local
results are bounded experiments, not proof over arbitrary fills; production
requires the Python service path or a deployed, verified integration. The
compiled simulator is offline, uses int64 with deliberately small generated
inputs, and is not wired into production. Classification follows owner decision
C: a local MET applies only to the stated experiment, not every possible input;
production MET requires the actual Python path. Commands use the existing
environment and no network. Local MET results below were rerun in this session.

| Metric | Target | Kernel/local check (exact command) | Kernel/local measured | Kernel status | Production status | Evidence / notes |
| --- | --- | --- | --- | --- | --- | --- |
| Position Accounting correctness | 100% | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_simulator.py --count 1000000000` | 4,000,000,000 transitions, 0 differences | MET | NOT_MET | Four-fill pseudo-random sequences start flat; compiled candidate vs independently formulated oracle. Does not cover duplicate delivery, recovery, arbitrary integers or full service accounting. |
| Realized PnL difference after declared rounding | 0 | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_simulator.py --count 1000000000` | 4,000,000,000 transitions, 0 differences | MET | NOT_MET | Nearest scaled price, ties upward; multipliers 1, 10, 50, 200. The candidate is not the production service. |
| Commission and tax accounting difference | 0 | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_simulator.py --count 1000000000` | 4,000,000,000 all-in fee additions, 0 differences | MET | NOT_MET | Oracle checks accumulation of supplied all-in fees, not broker fee calculation or settlement. Flat-position accounting is retained across covered checkpoint recovery cases, but eviction and unattributed or settled recovery can still lose per-position fees; broker statement reconciliation also remains outstanding. |
| Position Update P99 | <=500 ns | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_kernel_bench.py position --count 1000000` | P50 23 ns; P99 26 ns; P99.99 53 ns | MET | NEEDS_PROD | Bounded arithmetic within a compiled loop; includes clock calls, excludes Python dispatch, lock, mapping, metrics and service integration. |
| Portfolio Exposure Update P99 | <=5 us | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_kernel_bench.py exposure --count 1000000` | P50 22 ns; P99 24 ns; P99.99 39 ns | MET | NEEDS_PROD | One marked position contribution replaced in an aggregate, not pending-order reservations or release. Unit 03 owns terminal release. |
| Mark-to-market Update P99 | <=10 us | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_kernel_bench.py mtm --count 1000000` | P50 22 ns; P99 24 ns; P99.99 40 ns | MET | NEEDS_PROD | One priced position's arithmetic contribution only; excludes snapshot, missing-price handling, locks and gauges. |
| Multi-strategy position isolation | 100% | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync pytest -q tests/unit/test_roadmap_unit05_account_isolation.py tests/unit/test_roadmap_unit05_recovery_collision.py tests/unit/test_roadmap_unit05_accounting.py tests/unit/test_roadmap_unit05_net_zero_recovery.py tests/unit/test_roadmap_unit05_flat_accounting.py tests/unit/test_position_recovery_merge.py --no-cov` | 27 tests passed; 10,000 distinct strategy keys and 10,000 account/strategy pairs asserted | MET | NOT_MET | Normal fills, offsetting recovery and cross-account preservation checked; unattributed legacy lots and account aliases remain unresolved. |
| Concurrent strategy account capacity | 10,000 | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync pytest -q tests/unit/test_roadmap_unit05_account_isolation.py tests/unit/test_roadmap_unit05_recovery_collision.py tests/unit/test_roadmap_unit05_accounting.py tests/unit/test_roadmap_unit05_net_zero_recovery.py tests/unit/test_roadmap_unit05_flat_accounting.py tests/unit/test_position_recovery_merge.py --no-cov` | 27 tests passed; 10,000 distinct strategy keys and 10,000 account/strategy pairs asserted | MET | MET | Actual Python PositionStore, multiplier stubbed, metrics disabled. No latency or hard capacity claim. |
| Accounting reconstruction at any event | 100% | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_reconstruction.py --count 1000000000` | 15,000,000,000 checkpoint/replay checks, 0 differences; 87.833 s | MET | NOT_MET | In-memory, bounded four-fill sequences: every checkpoint prefix and later event compared to independent arithmetic oracle. No crashes, durable storage or dedup. Production periodic checkpoint has no durable event-sequenced exactly-once replay boundary. |
| Checkpoint Recovery P99 | <=100 ms | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_checkpoint_bench.py --count 1000000` | P50 19,102 ns; P99 52,476 ns; P99.99 325,602 ns | MET | NEEDS_PROD | Parse, hash and checkpoint-only restoration of one position from cached local file; logging suppressed. Excludes startup, reconciliation, replay, cold storage and 10,000 positions. |
| Random accounting event sequences | 10^9 | `UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_simulator.py --count 1000000000` | 1,000,000,000 sequences, 4,000,000,000 transitions, 0 differences; 54.984 s | MET | NEEDS_PROD | Seed 5, four fills per sequence. Candidate and independent arithmetic oracle are compiled; not a billion production Python sequences. |

Offline shadow comparison:
`UV_CACHE_DIR=/tmp/roadmap05-uv-cache uv run --no-sync python scripts/roadmap/unit05_shadow.py --count 1000000`
reported 1,000,000 inputs and 0 mismatches against Python `Position.update`.
Python P50/P99/P99.99 were 428/1,043/18,785 ns; Numba dispatch was
474/1,309/21,755 ns. This measures a Python-to-Numba call, not the compiled-loop
latency or `PositionStore.on_fill`.

The collision regressions failed before the fix: the old valuation returned
100,000 instead of 500,000 and the checkpoint replaced an older file while
silently omitting the recovered lot. A checkpoint key collision now raises
before writing, preserving the previous file; operators must resolve the
collision because a checkpoint is not refreshed in that state. Nonpositive
marks previously produced -2,800,000 and -2,800,003 for the test book and
are now skipped. A cross-account alias collision previously assigned the first of two recovered lots to the wrong account; it now leaves both pending. The analytics report regression returned 3 NTD instead of
2 NTD before the fee fix. These are specific regressions, not proof of all
accounting states.

Dual recovery previously discarded opposing strategy positions whenever their
sum and the broker quantity were both zero. The regression failed before the
fix (expected long quantity 2, got 0); recovery now retains both lots for
unsettled instruments. A separate regression checks that settled contracts are
still omitted. In sim mode the preserved book is reported as not comparable,
including when its net is zero. Broker net quantity cannot independently
verify the strategy split, so this preserves checkpoint attribution rather than
proving it.

Recovery formerly discarded flat positions' accrued realized PnL and fees;
both checkpoint-only and dual recovery regressions failed before the fix
(expected realized baseline 200,000, got 0). Attributed flat history is now
retained, checkpointed again and merged only into the exact account/strategy;
the portfolio total is checked for double counting. Flat entries without a
strategy, settled instruments, and previously evicted entries remain outside
this guarantee.

The reconstruction-model break probe modified the oracle in a temporary copy
to add one fee unit: 14,000 of 15,000 checks detected the injected error.

Unverified cross-account recovery aliases are no longer merged: even one unmatched
lot stays pending, while the new fill is recorded under its own account. The
regression first failed because the other account's realized baseline was 30
instead of 0. Verified alias mapping is still required: a legitimate alias can
now leave offsetting entries and an incomplete realized PnL rather than being
automatically resolved.

Remaining safety gaps include unattributed legacy lots, unknown broker-only
cost basis, lack of event-sequenced durable replay and unit 03's outstanding
exposure release on terminal fills and cancellations. In particular,
`_seed_from_recovery` substitutes the first fill price for an unknown cost
basis; that can make an incomplete valuation appear complete and cannot
recover the true realized PnL. The checkpoint has no atomic event sequence
shared with router deduplication and the recorder. Resolving these requires
an explicit unknown-accounting state and a durable replay boundary across
the owning units, not merely a faster local arithmetic kernel.
The one-position local latency tests do not establish full-book latency.

Validation limitations: the repository's `make check` reached the dependency
boundary and failed because the offline environment has no cached
`import-linter`. In an earlier round, the modified analytics SQL failed the query guard's existing
large-table full-scan rule; it was not executed against ClickHouse. A standalone
pytest/asyncio `to_thread` test outside the repository reproduced the event
loop teardown timeout, so async pytest completion is not verified here.
