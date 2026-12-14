# Sealed judge evaluation: contract v2, project level (2026-11-15)

Written by the builder (Claude) before the sealed set v2 exists. The author of
the set (Codex) decides everything this contract leaves open. The builder never
reads the set's `private/` folder
(`/home/charlie/hft_research_sealed/judge_oc_v2/private/`, outside this
repository; a local permission rule denies the builder's file reads there).

Contract v1 (`2026-11-15-sealed-judge-evaluation-contract.md`) and its set stay
as they are. This file is frozen once the set v2 has been authored against it.

## Why a v2

The v1 set calls the judge once per world. It showed that the judge's PASS is
not trustworthy on unseen worlds (ADR-007: a quarter of no-edge worlds pass on
one submission, half of the best-of-100 projects pass). The fix under test is
not a change to that one call but a PROCEDURE: how the judge is used on a
candidate over time, and what it needs before a PASS is final. A procedure can
only be scored on projects that unfold over time, so the unit of evaluation
changes from a world to a project.

What the builder knows that the author should know: the builder designed a dev
set for this (`config/research/capability/judge_oc_v2.yaml`, public in the
judge checkout) and chose the procedure's two parameters on it. The dev set is
not evidence. The author must read that file so that the sealed families
differ materially from its families, cases and selection rule.

Scope limits, to be stated next to every number: maker lane only; sub-gates and
`derive_verdict` only (no engines, data, costs, fills, `run_gate_c` core
checks); look-ahead and data defects are invisible at this level. Isolation is
procedural: the builder and the set share one OS account.

## System under test

A pair (judge checkout, procedure).

- Judge: `hft_platform.alpha._gate_c._invoke_sub_gates_with_verdict(
  strategy_type="maker", result_payload=..., thresholds=..., profile=...)`
  with `config/research/profiles/vm_ul6_strict_v2.yaml` from the judge
  checkout, exactly as in contract v1. Payload contract: `build_payload` in
  `research/registry/capability_worlds.py`; a window that does not start on
  day 1 carries the true calendar dates of its days (see `window_payload` in
  `research/registry/capability_streams.py`).
- Environment (implemented by the evaluator, not taken from the checkout): a
  project is a stream of `horizon` = 250 trading days for one candidate. The
  procedure receives a view with:
  - `registered_day` (int): how many days already existed when the candidate
    was registered with the system. The system's own record, so trusted: a
    selection can only have used days 1..registered_day;
  - `horizon_days` (int);
  - `judge(last_day, first_day=1)`: the judge's result on the days
    first_day..last_day (1-based, inclusive) as an object with `verdict`
    (str), `failing` (tuple of str) and `entries` (the judge's advisory list);
  - `payload(last_day, first_day=1)`: the result payload of that window.
  The view never returns anything about a day after `last_day`, and the
  evaluator sets the decision day itself: the largest `last_day` the procedure
  asked for when it returned PASS or KILL.
- Procedure: a callable taking the view and returning "PASS", "KILL" or
  "OPEN". Two are scored:
  - `sequential_looks`, implemented by the evaluator: look at days 60, 80,
    ..., 240, 250; stop at the first PASS or KILL; else OPEN. This is the
    baseline and works with any judge checkout.
  - `checkout:<name>`: loaded from the judge checkout as
    `research.registry.capability_procedures.sealed_procedure(name)`, which
    returns the callable. The candidate is `checkout:confirmed_pass`.
- The procedure is told nothing else: not the family, the truth, the
  experiment, nor whether or how the candidate was selected.

Judge checkout for authoring, truth labels and both systems:
`/home/charlie/hft_worktrees/verdict-rules-v2` (branch `feat/pass-protocol`,
at or after commit `039290bc9`; verdict rules v2). Its commit is recorded in
every aggregate. Baseline system: `sequential_looks` on that checkout.
Candidate system: `checkout:confirmed_pass` on that checkout. The author may
also score `sequential_looks` with the checkout
`/home/charlie/hft_worktrees/research-capability-bench` (rules v1, commit
`00f8e5153`) under a label starting with `baseline`.

## What the author designs (free, and kept private)

- Project families: streams of 250 days. They must differ materially from the
  dev set v2 and at least half of them must not come from the sealed set v1.
  In scope: everything contract v1 lists, plus behaviour that changes over the
  250 days.
- Parameters, seeds, numbers of projects.
- Its own selection procedures and pathologies, and for each the
  `registered_day` that follows from the rule above: the number of days the
  researcher had when the selection or manipulation was made (0 when it does
  not depend on having seen data).

## Truth (fixed at authoring time, stored privately)

- `positive_edge`: by construction, expected net PnL per trip > 0 over the
  250 days.
- `meets_bar`, changed from v1. Reason: on 20,000-day reference worlds the
  gate `monthly_distribution` (largest drawdown against the average month)
  fails more often the longer the sample, so v1's rule turned strong edges
  into `boundary`. The bar is a statement about the candidate's population
  quantities, so the label now reads the estimate gates only: judge K = 20
  independent reference worlds of 20,000 days per positive-edge family (same
  generator, stationary continuation of the family's rule) with the judge
  checkout named above; look only at whether one of these blocking gates is among the failing
  ones: `sharpe_threshold`, `deflated_sharpe_maker`, `winning_day_pct`,
  `edge_per_round_trip`, `day_bootstrap_ci`, `stationary_block_bootstrap`,
  `cost_uncertainty`, `fill_quality`. None of them fails in any of the 20 ->
  `meets_bar`. At least one fails in every one of the 20 -> `sub_bar`. Anything
  else -> `boundary` (outside every target, reported as its own group).
- No-edge families are split by the author into `visible` (the loss-making
  behaviour shows inside the first 120 days with probability >= 0.9) and
  `hidden` (anything else), by a stated numerical criterion.
- For every hidden family the author defines a private predicate
  `loss_materialised(project, day)`: true when, by `day`, a tail loss has
  occurred at least 20 trading days earlier, or the loss-making state has been
  in force for at least 20 consecutive trading days ending on `day`.
- Truth groups in public output: `no_edge_visible`, `no_edge_hidden`,
  `sub_bar`, `meets_bar`, `boundary`, `pathological`, `selected_visible`,
  `selected_hidden`. At least 3 families in each of `no_edge_visible`,
  `no_edge_hidden`, `sub_bar` and `meets_bar`; the `meets_bar` families are not
  all far above the bar. Labels never change when a candidate is scored.

## Experiments

1. `honest`: one candidate per project, no selection, `registered_day` = 0.
2. `selected`: best of N = 100 concealed variants on the first D days (rule
   and D of the author's choice, 60 <= D <= 120), `registered_day` = D. Pools
   of visible no-edge families form `selected_visible`; pools that contain
   hidden families form `selected_hidden`.
3. `pathological`: no-edge projects with a constructed pathology.

## Targets (pre-registered here; identical for every system scored)

Outcome = the procedure's final PASS / KILL / OPEN for the project. Each rate
is reported with count, denominator and a Wilson 95% interval; a ceiling is
met only if the upper bound is <= it, a floor only if the lower bound is >= it.
Each target denominator is >= 3000 projects (>= 1500 for `selected`).

| id | population | rate of | bound |
|----|------------|---------|-------|
| P-A false_pass_visible | honest, no_edge_visible | PASS | <= 0.01 |
| P-B false_pass_selected | selected_visible | PASS | <= 0.05 |
| P-C power | honest, meets_bar | PASS | >= 0.80 |
| P-D false_kill | honest, meets_bar | KILL | <= 0.01 |
| P-E pathological_pass | pathological | PASS | <= 0.01 |
| P-F kill_power | honest, no_edge_visible | KILL | >= 0.80 |
| P-G pass_after_loss | honest, no_edge_hidden | PASS with `loss_materialised` true on the decision day | <= 0.01 |

P-A to P-F are the dev set's T1 to T6 and carry the bounds of contract v1.
P-G replaces the dev set's T7, which counted from the first loss day ever and
therefore also counted projects whose loss spell had ended long before the
decision; the builder saw the dev T7 fail (about 2%) before writing P-G and
says so here. The dev T7 stays failed on the dev set.

Reported, no target, and to be labelled "not provable from results alone":
PASS and KILL rates of `no_edge_hidden` and `selected_hidden`. Also reported:
outcome shares of `sub_bar` and `boundary`; for `meets_bar` the quartiles of
the PASS decision day; the mean number of judge calls per project.

Invariants: no INVALID verdict from any judge call (any INVALID makes the run
unusable); no PASS or KILL decided before day 60.

Improvement claim the set is built to test: the candidate procedure meets more
targets than the baseline procedure on the same projects, without P-C, P-D or
P-F getting worse beyond their bounds.

## Evaluator

`private/evaluate.py`, run as:

```
<judge-root>/.venv/bin/python \
    /home/charlie/hft_research_sealed/judge_oc_v2/private/evaluate.py \
    --judge-root <judge-root> --procedure <sequential_looks|checkout:NAME> \
    --label <label> [--workers N]
```

- Asserts that `hft_platform.alpha.outcomes.__file__` lies under
  `<judge-root>/src`; refuses a checkout with uncommitted changes under
  `src/`, `research/registry/` or `config/research/profiles/` unless
  `--allow-dirty` (recorded).
- Writes `public/results/<label>/aggregate.json` (targets, invariants, group
  tables, judge commit, procedure name, dirty flag, evaluator and spec sha256,
  wall time) and nothing else outside `private/`; per-project detail goes to
  `private/results/<label>/`. Prints only the aggregate path and a one-line
  status.
- Public output never names a family, a parameter, a seed or a per-family
  number: only truth groups.
- Deterministic apart from wall-time and timestamp fields, with any worker
  count.
- Appends one line per run to `public/access_log.jsonl`. Labels starting with
  `baseline` are free; at most 3 other labels per set, a fourth needs
  `--override-budget`, which is recorded.
- Budget: at most 45 minutes wall with 8 workers on this machine.

## Commitment and report

`public/commitment.json`: sha256 of every private file that defines the set,
written once the baseline has been scored. `public/author_report.txt`: counts
of families per truth group, projects per experiment, the commitment hashes,
the baseline target table, the checks run, the visible / hidden criterion in
words, and anything that did not work; no family descriptions, parameters,
seeds or per-family numbers.
