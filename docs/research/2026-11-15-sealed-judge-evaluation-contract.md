# Sealed judge evaluation: contract (v1, 2026-11-15)

Written by the builder (Claude) before the sealed set exists and before any
judge change. The author of the sealed set (Codex) decides everything this
contract leaves open. The builder never reads the set's `private/` folder
(`/home/charlie/hft_research_sealed/judge_oc/private/`, outside this
repository; a local permission rule denies the builder's file reads there).

This file is frozen once the sealed set has been authored against it: add a
v2 contract, never edit this one.

## Purpose

Measure, on synthetic worlds the builder has never seen, how often the strict
Gate C judge (maker lane) returns each verdict when the truth is known by
construction. The same sealed set scores the baseline judge and later
candidate judges, so an improvement claim rests on worlds the candidate was
not tuned on.

Scope limits, to be stated next to every number taken from it: maker lane
only; sub-gates and `derive_verdict` only (no engines, data, costs, fills,
`run_gate_c` core checks); look-ahead and data defects are invisible at this
level. Isolation is procedural: the builder and the set share one OS account.

## Judge under test

- Entry point: `hft_platform.alpha._gate_c._invoke_sub_gates_with_verdict(
  strategy_type="maker", result_payload=..., thresholds=..., profile=...)`
  with the profile `config/research/profiles/vm_ul6_strict_v2.yaml` loaded
  from the judge checkout, thresholds = that profile's own maker thresholds,
  no `core_checks`, no calibration profile.
- How the public dev benchmark calls it: `research/registry/
  capability_judge_oc.py` and `capability_worlds.py` at commit `00f8e5153`
  (checkout `/home/charlie/hft_worktrees/research-capability-bench`). The
  payload shape `build_payload` produces there is the payload contract. Reuse
  `build_payload` from the judge checkout or re-implement it; do not change
  the field set.
- The evaluator runs with the judge checkout's own interpreter
  (`<judge-root>/.venv/bin/python`) and asserts that
  `hft_platform.alpha.outcomes.__file__` lies under `<judge-root>/src`.
- Baseline judge: commit `00f8e5153`, checkout
  `/home/charlie/hft_worktrees/research-capability-bench` (kept at that
  commit).

## What the author designs (free, and kept private)

- World families. They must differ materially from the public dev benchmark
  (`config/research/capability/judge_oc_v1.yaml`: i.i.d. Student-t trips,
  Poisson trip counts, classes at edge 0/-2/4/15 points and Sharpe 2/4/8).
  In scope, for example: skewed trip PnL in either direction, regime
  switching or decaying edge, volatility clustering across days,
  over-dispersed or trending trip counts, serial correlation across trips or
  days, different trips per day, parameter values between and beyond the dev
  classes. Residual-position fields stay flat as in `build_payload`.
- Parameters, seeds, numbers of worlds, and the horizons (trading days)
  within 60..250, plus 40 for the sample-floor invariant.
- Its own pathological no-edge cases and its own selection procedures.

## Truth labels (fixed at authoring time, stored privately)

- `positive_edge`: by construction, expected net PnL per trip > 0 over the
  world's whole horizon.
- `meets_bar`: judge K = 20 independent reference worlds of 20,000 days per
  family with the BASELINE judge. All 20 PASS -> `meets_bar`. None PASS ->
  `below_bar`. Anything else -> `boundary` (excluded from every target,
  reported as its own group). Labels never change when a candidate is scored.
- Truth groups used in public output: `no_edge` (positive_edge false),
  `sub_bar` (positive edge, below_bar), `meets_bar`, `boundary`,
  `pathological` (no edge, constructed pathology), `selection` (no edge,
  best-of-N).
- The set contains at least 3 families in each of `no_edge`, `sub_bar` and
  `meets_bar`, and the `meets_bar` families are not all far above the bar.

## Experiments

1. `single`: one honest submission per world, at each horizon.
2. `selection`: best of N concealed no-edge variants (selection rule of the
   author's choice, on the same days), judged without telling the judge N.
   N = 100 is mandatory; other N optional.
3. `pathological`: no-edge worlds with a constructed pathology.
4. `sequential`: one world grown over time; the judge looks every 20 trading
   days from 60 to 250 (60, 80, ..., 240, 250). The project stops at its
   first PASS or first KILL; otherwise it ends at 250 days with its last
   verdict. Run for `no_edge`, `sub_bar` and `meets_bar` families.

## Targets (pre-registered here; identical for baseline and candidates)

Each rate is reported with count, denominator and a Wilson 95% interval. A
ceiling is met only if the interval's upper bound is <= the ceiling; a floor
only if the lower bound is >= the floor. Each target denominator is >= 3000
worlds (>= 1500 projects for `selection` and `sequential`).

| id | population | rate of | bound |
|----|------------|---------|-------|
| S-A false_pass_single | single, no_edge, days >= 60 | PASS | <= 0.01 |
| S-B false_pass_best_of_100 | selection, N = 100 | PASS | <= 0.05 |
| S-C power_at_120_days | single, meets_bar, days = 120 | PASS | >= 0.80 |
| S-D false_kill | single, meets_bar, days >= 60 | KILL | <= 0.01 |
| S-E pathological_pass | pathological | PASS | <= 0.01 |
| S-F kill_power_at_250_days | single, no_edge, days = 250 | KILL | >= 0.80 |
| S-G sequential_false_pass | sequential, no_edge | ever PASS | <= 0.01 |
| S-H sequential_false_kill | sequential, meets_bar | ever KILL | <= 0.01 |

S-F exists so that a judge cannot meet S-D by never killing. S-G exists
because a judge that kills less lets a project be looked at more often.

Invariants: no INVALID verdict anywhere (any INVALID makes the run
unusable); no KILL and no PASS at 40 days.

Also reported, no target: verdict counts per truth group x horizon; for
`sub_bar`, the shares PASS / KILL / other in `single` at each horizon and the
final-state shares in `sequential`.

## Evaluator

`private/evaluate.py`, run as:

```
<judge-root>/.venv/bin/python \
    /home/charlie/hft_research_sealed/judge_oc/private/evaluate.py \
    --judge-root <judge-root> --label <label> [--workers N]
```

- Writes `public/results/<label>/aggregate.json` (targets, invariants, the
  group x horizon tables, judge commit, dirty flag, evaluator and spec
  sha256, wall time) and nothing else outside `private/`. Per-world detail
  goes to `private/results/<label>/`.
- Prints only the path of the aggregate file and a one-line status.
- Public output never names a family, a parameter, a seed, or a per-family
  number: only truth groups and horizons.
- Deterministic: the same judge commit gives a byte-identical aggregate
  apart from the wall-time and timestamp fields, with any worker count.
- Refuses a judge checkout with uncommitted changes under `src/` or
  `config/research/profiles/` unless `--allow-dirty` (recorded).
- Appends one line per run to `public/access_log.jsonl` (UTC time, label,
  judge commit, dirty flag, aggregate sha256). Refuses a fourth distinct
  candidate label (labels not starting with `baseline`) unless
  `--override-budget` is given, and records the override.
- Budget: at most 30 minutes wall with 8 workers on this machine (20 cores;
  each process under 2 GB).

## Commitment

`public/commitment.json`: sha256 of every file under `private/` that defines
the set (spec, generator, evaluator, truth labels), written once the baseline
has been scored, so a later change to the set is detectable.
