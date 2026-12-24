# ADR-007: Verdict rules v2 — a KILL needs evidence, not a point estimate

## Status
Proposed (2026-11-15). Amends ADR-005 §3. Changes no gate threshold, floor or PASS condition.

## Context
ADR-005 §3 defined a powered FAIL in two ways: for an estimate gate "the confidence interval
excludes the threshold", for a property gate "the minimum-sample gate passed". The code
implemented neither. No sub-gate reported `powered`, so `derive_verdict` treated every blocking
FAIL as powered once `min_sample_size` passed.

The judge operating-characteristic benchmark (`config/research/capability/judge_oc_v1.yaml`,
maker lane, sub-gates and `derive_verdict` only, synthetic round-trip results) measured the
consequence at commit `2c7f052e4`:

- a world that passes with unlimited data was killed in 433 of 3000 runs (14.4%; 40.1% at 60
  days, 2.8% at 120, 0.4% at 250). A KILL is permanent;
- no run out of 44,809 ended INCONCLUSIVE;
- at 60 days the kills came mostly from `monthly_distribution` (306 of 1000) and `max_drawdown`
  (180 of 1000), both property gates. Implementing §3 as written would have left them in place.

A drawdown measured against the running peak, a day's share of total PnL, or a month's share
all shrink as a positive-drift series grows. On a short sample their failure describes the
sample, not the candidate.

## Decision

### 1. A FAIL is powered only on evidence
`derive_verdict` rules v2: a blocking FAIL is powered when the sample gate passed **and** the
check's own evidence test, when it has one, says so. The evidence tests live in one module,
`src/hft_platform/alpha/_sub_gates/power.py`, and read each threshold from the metrics the gate
reported, so they cannot drift from the gate's comparison.

| Kind | Gates | Powered when |
|---|---|---|
| Estimate | `sharpe_threshold`, `deflated_sharpe_maker`, `winning_day_pct`, `edge_per_round_trip`, `day_bootstrap_ci`, `stationary_block_bootstrap`, `cost_uncertainty`, `fill_quality` (pnl-per-fill leg), and Gate C's maker checks `gate_c.sharpe_is`, `gate_c.winning_day_pct`, `gate_c.pnl_per_fill` | the one-sided 99.5% bound of the estimate, on the side that favours the candidate, still fails the threshold |
| Robustness | `max_drawdown`, `single_day_dominance`, `loo_day_sensitivity`, `outlier_trade_removal`, `trade_concentration`, `monthly_distribution`, `inventory_mtm`, `force_flat_residual`, `fill_rate_validation`, `replay_parity`, `gate_c.max_drawdown`, and the adverse-fill leg of `fill_quality` | never on its own |
| Unclassified | every other check: `ic_evaluation` and the taker core checks (`gate_c.sharpe_oos`, `stat_tests`, `walk_forward`, `parameter_optimization`, `stress_backtest`, `parameter_robustness`, `trend_contamination`, `turnover`) | the sample gate passed (the v1 stand-in) |

Bounds use the Student-t quantile for the number of days the test reads. Standard errors are
per trading day, widened for serial correlation (Bartlett weights over the profile's block
size) and never narrowed by it. An estimate gate whose inputs are missing or degenerate, or
whose test breaks, is not powered. A Gate C maker check is tested only when the value it
reports is the one its daily rows give (within 2%); otherwise it is not powered.
`deflated_sharpe_maker` is tested against its fixed floor, not against the selection penalty,
which shrinks as days are added. The confidence level is 99.5% one-sided because a KILL is
permanent and a candidate may be judged more than once.

An INCONCLUSIVE reason reads `<check>:underpowered` when more data could decide it and
`<check>:not_robust` when a robustness check failed.

### 2. What does not change
A PASS still needs every blocking gate to pass. A robustness FAIL still blocks a PASS; it now
yields INCONCLUSIVE instead of KILL. Thresholds, profiles and the blocking list are untouched.
`VERDICT_RULES_VERSION` becomes `v2` and is recorded in every RunStamp.

### 3. Departure from ADR-005 §3
§3 let a property gate kill once the sample gate passed. v2 does not. Reason: the measurement
above. Cost: a candidate that fails only robustness gates stays INCONCLUSIVE until an estimate
gate decides, which takes more days, and a candidate that is looked at more often has more
chances of a false PASS. Both costs are measured, not assumed (§4).

### 4. How the change is judged
- `judge_oc_v1`, unchanged, re-run at the v2 commit (dev set; its targets predate both judges).
- A sealed set authored by Codex under
  `docs/research/2026-11-15-sealed-judge-evaluation-contract.md`, which the builder cannot read.
  Its targets include a kill-power floor (a judge must not meet the false-kill ceiling by never
  killing) and sequential-look ceilings (a judge that kills less is looked at more).

Measured results are appended below once both runs exist. A target that is not met is recorded
as not met.

## Consequences
- Pros: a KILL states that the data rules the candidate out; "the evidence is fragile" and "not
  enough data to tell" become visible as INCONCLUSIVE.
- Cons: fewer candidates are closed early. A candidate that fails only robustness checks has
  no expiry and no count of how often it was looked at; it needs a stopping rule (not decided
  here). The taker lane keeps the v1 stand-in and is not measured by either benchmark. Neither
  benchmark passes Gate C core checks, so the maker core-check path is covered by unit tests
  only. `inventory_mtm` is classed as robustness although it gates a ratio: a candidate losing
  money through residual marks is not killed by that check.
- Not decided here: the trial registry that makes the multiple-testing count mandatory, and a
  horizon after which an INCONCLUSIVE candidate is closed.

## Measured results

### Dev set: `judge_oc_v1`, unchanged (spec sha256 `fa75dad3...`), 44,809 worlds per run
Baseline: rules v1 at `2c7f052e4`. Candidate: rules v2, source tree of `676349abd`. Scope as
stated in the spec: maker lane, sub-gates and `derive_verdict` only, no core checks.

| Target (pre-registered) | Bound | Rules v1 | Rules v2 |
|---|---|---|---|
| no-edge world passes on one submission | <= 1% | 5/9000, met | 5/9000, met |
| best of 100 no-edge variants passes | <= 5% | 131/1600 (8.2%), not met | 131/1600 (8.2%), not met |
| world that meets the bar passes at 120 days | >= 80% | 972/1000, met | 972/1000, met |
| world that meets the bar is killed | <= 1% | 433/3000 (14.4%), not met | 0/3000 (upper bound 0.13%), met |
| pathological no-edge world passes | <= 1% | 31/4000 (upper bound 1.10%), not met | 31/4000, not met |

Both invariants hold in both runs (no INVALID; no KILL or PASS at 40 days). Every PASS count
is identical cell by cell: v2 moved verdicts between KILL and INCONCLUSIVE only.

What v2 costs, from the same run (no target was registered for these on the dev set):
- no-edge worlds killed at 250 days: 1000/1000 (`null`), 1000/1000 (`cost_negative`),
  746/1000 (`null_wide`); at 60 days 924, 989 and 183 of 1000. Under v1 all were killed.
- a positive edge below the bar (`below_floor_sr2`, 4 points per trip) is killed in 137, 281
  and 607 of 1000 runs at 60, 120 and 250 days; under v1 in 980 or more.
- the two selection and pathology targets are untouched: they are PASS-side failures and need
  a different fix (trial registry, hold-out gating).

The spec's truth label for the knife-edge class `above_bar_sr4` is INCONCLUSIVE under v2 even
at 20,000 days (its winning-day share sits on the 60% floor), so it stays outside the
"meets the bar" targets, as it did under v1.

The v2 run was repeated on a clean tree at `18029887b` with a different worker count:
`summary.json` and `worlds.csv` are byte-identical to the first v2 run.

### Sealed set (authored by Codex, `~/hft_research_sealed/judge_oc`, commitment written before the candidate was scored)
45,000 judged submissions per run; 3 no-edge, 3 sub-bar, 3 meets-bar and 2 pathological
families the builder has not seen. Same scope limits as the dev set. Baseline `2c7f052e4`
(two runs, equal apart from time fields); candidate `18029887b` (submission 1 of 3).

| Target (pre-registered in the contract) | Bound | Rules v1 | Rules v2 |
|---|---|---|---|
| S-A no-edge world passes, one submission | <= 1% | 2327/9000 (25.9%), not met | 2327/9000 (25.9%), not met |
| S-B best of 100 no-edge variants passes | <= 5% | 783/1500 (52.2%), not met | 783/1500 (52.2%), not met |
| S-C meets-bar world passes at 120 days | >= 80% | 2785/3000 (92.8%), met | 2785/3000 (92.8%), met |
| S-D meets-bar world is killed | <= 1% | 900/9000 (10.0%), not met | 21/9000 (0.23%), met |
| S-E pathological no-edge world passes | <= 1% | 950/3000 (31.7%), not met | 950/3000 (31.7%), not met |
| S-F no-edge world is killed at 250 days | >= 80% | 2392/3000 (79.7%), not met | 1871/3000 (62.4%), not met |
| S-G no-edge project ever passes over 11 looks | <= 1% | 459/1500 (30.6%), not met | 470/1500 (31.3%), not met |
| S-H meets-bar project is ever killed over 11 looks | <= 1% | 309/1500 (20.6%), not met | 8/1500 (0.53%, upper bound 1.05%), not met |

Both invariants hold in both runs. The builder wrote its predictions before the candidate run
(PASS-side counts unchanged, S-D and S-H near zero, S-F lower, S-G higher); all held.

Reading:
- v2 does what it was built for. Over 11 looks a meets-bar project ends in PASS 1488 times
  out of 1500 (1191 under v1) and is killed 8 times (309 under v1). S-H misses its ceiling by
  the interval's upper bound.
- v2 costs kill power (S-F), and more looks let more sub-bar projects through: a real edge
  below the bar ends in PASS in 509 of 1500 projects, against 321 under v1.
- The PASS side fails on worlds the builder did not design, under both rule sets: a quarter of
  no-edge worlds pass on one honest submission. The dev set (5/9000) did not show this. The
  author states, in counts only, that in 1 of the 3 no-edge families the absence of edge lies
  mostly outside what a sample of the judged length shows; the other 2 are detectable in
  principle. v2 does not change any PASS condition and cannot address this.
- Verdict: v2 is an improvement on the KILL side only. The judge as a whole meets 2 of 8
  sealed targets (1 of 8 under v1) and is not fit to certify a PASS on unseen worlds.
