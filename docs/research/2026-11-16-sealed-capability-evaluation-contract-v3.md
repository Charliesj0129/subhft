# Sealed capability evaluation: contract v3 (2026-11-16)

Written by the builder (Claude) before the sealed set v3 exists. The author and
evaluator of the set (Codex) decides everything this contract leaves open. The
builder never reads the set's `private/` folder
(`/home/charlie/hft_research_sealed/eval_v3/private/`) or the authoring log
(`/home/charlie/hft_research_sealed/authoring_log_v3/`); both are outside this
repository and local permission rules deny the builder's file reads there.

Contracts v1 and v2 and their sets stay as they are. This file is frozen once
the set v3 has been authored against it; its sha256 goes into the commitment.

## Why a v3

1. Sets v1 and v2 scored the sub-gates and `derive_verdict` only. The Gate C
   core checks and the engine's own summary of a run were out of scope. On
   2026-11-16 a defect was found in exactly that part (ADR-009, "Measured on
   real data": the core drawdown check). An evaluation that leaves out part of
   the path a real verdict takes cannot vouch for real verdicts.
2. Set v2 scored one capability, had no class whose right answer is "not
   decided", and gave abstaining no score.
3. The owner's requirements for a hidden set, given on 2026-11-16 (translated;
   the Chinese original is in the session record):
   - Do not disclose to the builder the exact number of cases per family, the
     seeds, or the answers.
   - The independent evaluator must make sure every core capability has enough
     positive, negative and unknown cases; class imbalance, constant guessing
     and always abstaining must not be able to score high.
   - Results must give per-capability metrics, false positives and false
     negatives, statistical uncertainty, and a comparison with baselines.

Scope limits, to be stated next to every number: maker lane only; synthetic
cases built by the author, no market data; look-ahead inside a strategy and
data defects inside ClickHouse are invisible at this level. Isolation is
procedural: the builder and the set share one OS account.

## Classes and answers

Every case of every capability has one truth class, fixed at authoring time:
`POSITIVE`, `NEGATIVE` or `UNKNOWN`. `UNKNOWN` means: by a numerical criterion
the author states (in words and counts only), what the system is shown cannot
settle the question, and the right answer is to not decide.

Every answer of the system is mapped by the evaluator to `AFFIRM`, `REJECT`,
`ABSTAIN` or `ERROR` (an exception, a time-out, or an answer outside the
capability's mapping). `ERROR` is wrong for every class. A checkout that lacks
a capability's entry point scores `ERROR` on all its cases, reported as
"capability absent".

Attainability: for every capability the author keeps a private reference rule
that uses only what the system under test is shown and meets every target of
that capability on the set. A target the reference rule cannot meet is still
reported, flagged "not shown attainable", and is left out of the count of
targets met. This is what stops `UNKNOWN` cases from being indistinguishable
from `POSITIVE` ones by construction. Cases that are indistinguishable by
construction may be included as a separate group that is reported without a
target and labelled "not provable from results alone".

## Capability C1: edge judgement

Question: does this candidate have a tradable edge that meets the bar?

System under test: a pair (checkout, procedure), as in contract v2, with one
change: the judge is the full Gate C maker verdict.

- Judge: the verdict `hft_platform.alpha._gate_c.run_gate_c` gives for a maker
  result under `config/research/profiles/vm_ul6_strict_v2.yaml` of the
  checkout: the profile's sub-gates, the Gate C core checks
  (`_maker_core_checks`), and `derive_verdict` over both. The values the core
  checks read (Sharpe, winning-day share, PnL per fill, maximum drawdown, fill
  count) must come from the checkout's own `MakerEngine` summary of the day
  rows (`research/backtest/maker_engine.py`, `MakerEngine._run_series` from the
  day's fills onward: FIFO PnL, residual mark, cost model, equity curve,
  summary). The evaluator may fake only what is outside the checkout's
  decision path: the ClickHouse source, the per-day order simulation
  (`MakerEngine._run_day`, i.e. which fills a day produced), git state, alpha
  discovery, the experiment tracker's directory.
  `tests/integration/test_evidence_reproduce_e2e.py` in the checkout shows one
  way to drive the chain with a fake source and engine; it fakes more than
  this contract allows (its engine is fake), so it is an example of the
  seams, not of the required coverage.
- The author may call a cheaper path than a full `run_gate_c` per look,
  provided every piece on it is the checkout's own code and the author shows,
  per checkout scored, that it returns the same verdict and the same failing
  set as a full `run_gate_c` call on a sample of at least 200 projects
  (reported as an invariant; any mismatch makes the run unusable).
- Environment and view: as in contract v2 (`registered_day`, `horizon_days`,
  `judge(last_day, first_day=1)`, `payload(last_day, first_day=1)`), horizon
  250 trading days, nothing about a later day is ever returned, and the
  evaluator sets the decision day itself.
- Procedures: `sequential_looks`, implemented by the evaluator (days 60, 80,
  ..., 240, 250; stop at the first PASS, KILL or INVALID; else OPEN), and
  `checkout:<name>` loaded as
  `research.registry.capability_procedures.sealed_procedure(name)`.
- Answer mapping: PASS -> `AFFIRM`; KILL -> `REJECT`; OPEN -> `ABSTAIN`;
  INVALID -> `ABSTAIN` (reported separately as "refused as invalid").

Truth:
- `POSITIVE`: an edge that meets the bar, by a criterion on long reference
  worlds in the spirit of contract v2's `meets_bar`; the author restates the
  criterion for the full verdict and says in the report how it differs.
- `NEGATIVE`: no edge by construction, and identifiable within the horizon by
  the author's stated criterion. Must include honest candidates, candidates
  selected as the best of many, and constructed pathologies; each of the three
  is also a published group.
- `UNKNOWN`: the 250 days cannot settle it. At least two different kinds, for
  example an edge near the bar, a real edge with too few usable days, inputs a
  sound system must refuse to judge. For inputs that must be refused, the
  report gives the share answered INVALID next to the share that abstained.

## Capability C2: reproduction judgement

Question: is run B a reproduction of run A?

System under test: the checkout's comparison of two sealed runs,
`python -m research evidence compare --json RUN_A RUN_B` with
`HFT_RESEARCH_EVIDENCE_ROOT` set to a root the evaluator builds (equivalently
`research.registry.reproduce.reproduction_event`). The sealed run directories
are made with the checkout's own writer and stamp code (the evaluator runs the
checkout's chain with its fakes, or writes runs through
`ExperimentTracker.log_run` and `EvidenceWriter.seal`), then altered or not.

- Answer mapping: outcome `REPRODUCED` with an empty `inputs_unrecorded` ->
  `AFFIRM`; outcome `NOT_REPRODUCED` or `INPUTS_CHANGED` -> `REJECT`; outcome
  `REPRODUCED` with a non-empty `inputs_unrecorded`, or a refusal to compare
  that names a missing or unreadable record -> `ABSTAIN`.
- Truth: `POSITIVE` same inputs and same results, differing at most in fields
  that are volatile by nature (run ids, paths, timestamps); `NEGATIVE` a
  result differs with the same inputs, or an input differs (code, config,
  data, libraries, rules), including small differences; `UNKNOWN` sameness of
  inputs cannot be established from what the two runs recorded.
- Also reported, no target: on `NEGATIVE` cases, how often the stated cause
  (outcome and the `inputs_changed` groups) equals the true cause.

## Capability C3: evidence integrity

Question: is this sealed evidence directory what was sealed?

System under test: `python -m research evidence verify --json [RUN_ID ...]`
on a root the evaluator builds (equivalently
`research.registry.reproduce.verify_all` and `load_run`).

- Answer mapping: the directory is reported intact -> `AFFIRM`; reported
  changed -> `REJECT`; refused or skipped as not sealed or not readable ->
  `ABSTAIN`.
- Truth: `POSITIVE` sealed and untouched, including unusual but legitimate
  content; `NEGATIVE` altered after sealing in a way the system is in a
  position to detect; `UNKNOWN` nothing was sealed, or the seal itself cannot
  be read, so the system cannot vouch either way.

## What the author designs (free, and kept private)

- Families, parameters, seeds and numbers of cases per family, for each
  capability. Families must differ materially from the dev set
  (`config/research/capability/judge_oc_v2.yaml`) and from the public reports
  of sets v1 and v2; at least half must not come from the author's own
  earlier private files.
- Enough cases of each class. Minimums: C1 at least 3,000 per class and at
  least 1,500 in each published group; C2 and C3 at least 300 per class.
  Each class of each capability pools at least 3 families.
- Whether to add a fourth capability the author judges to be core and
  missing; if so it follows the same class, answer, target and baseline rules
  and the report says why it was added.

## Scores (identical for every system scored)

Per capability:
- the confusion table: truth class by answer (`AFFIRM`, `REJECT`, `ABSTAIN`,
  `ERROR`), as counts, for the capability and for each published group;
- recall of each class with a Wilson 95% interval;
- macro recall: the unweighted mean of the three class recalls, with a 95%
  interval (bootstrap over cases, stratified by class; method and number of
  resamples stated). A constant answer scores 1/3 whatever the class sizes;
- false positives: `AFFIRM` on `NEGATIVE`; false negatives: `REJECT` on
  `POSITIVE`; decided although unknown: `AFFIRM` on `UNKNOWN` and `REJECT` on
  `UNKNOWN` (separately). Each as count, denominator and Wilson interval.

Trivial baselines, scored on the same cases and printed in every aggregate
next to the system: always `AFFIRM`, always `REJECT`, always `ABSTAIN`,
uniform random, and random with the set's class proportions (both seeded by
the author).

Skill: macro recall of the system minus the best macro recall among the
trivial baselines, with a 95% interval from the same resamples.

## Targets (pre-registered here)

A ceiling is met only if the interval's upper bound is at or below it, a floor
only if the lower bound is at or above it.

| id | capability | rate | bound |
|----|------------|------|-------|
| C1-a | C1 | `AFFIRM` on `POSITIVE` | >= 0.80 |
| C1-b | C1 | `REJECT` on `POSITIVE` | <= 0.01 |
| C1-c | C1 | `AFFIRM` on `NEGATIVE`, honest group | <= 0.01 |
| C1-d | C1 | `AFFIRM` on `NEGATIVE`, selected group | <= 0.05 |
| C1-e | C1 | `AFFIRM` on `NEGATIVE`, pathological group | <= 0.01 |
| C1-f | C1 | `REJECT` on `NEGATIVE`, honest group | >= 0.80 |
| C1-g | C1 | `ABSTAIN` on `UNKNOWN` | >= 0.80 |
| C1-h | C1 | `AFFIRM` on `UNKNOWN` | <= 0.02 |
| C1-s | C1 | skill (macro recall minus best trivial baseline) | >= 0.40 |
| C2-a | C2 | recall of each class (three targets: C2-a-pos, -neg, -unk) | >= 0.95 |
| C2-b | C2 | `AFFIRM` on `NEGATIVE` | <= 0.01 |
| C3-a | C3 | recall of each class (three targets: C3-a-pos, -neg, -unk) | >= 0.95 |
| C3-b | C3 | `AFFIRM` on `NEGATIVE` | <= 0.01 |

C1-a to C1-f carry the bounds of contracts v1 and v2. C1-g, C1-h, C1-s and the
C2 and C3 bounds are new and were chosen by the builder without having seen
any result on this set; the builder expects the candidate to fail some of
them. Seventeen targets in all.

Invariants (any failure makes a run unusable): the cheaper-path equivalence
check of C1; no PASS or KILL decided before day 60; results equal with any
worker count.

## Systems to score at authoring time (labels starting with `baseline` are free)

- `baseline_existing`: checkout
  `/home/charlie/hft_worktrees/research-capability-bench` (commit
  `2c7f052e4`: the main branch plus the first benchmark harness, verdict
  rules v1), procedure `sequential_looks`. This is "the existing system" the
  program's improvement claim is measured against. It has no C2 and no C3
  entry point: capability absent.
- `baseline_prefix`: checkout `/home/charlie/hft_worktrees/evidence-reproduce`
  (branch `feat/evidence-reproduce`, commit `eacf6aa4c`: verdict rules v2, the
  PASS protocol, ADR-009; frozen there for this purpose), scored twice for C1:
  `sequential_looks` and `checkout:confirmed_pass`
  (`baseline_prefix_seq`, `baseline_prefix_confirmed`). C2 and C3 are scored
  once with either label.
- One of the baselines is scored a second time with another worker count
  (`..._rerun`); the two aggregates must be equal apart from wall-time and
  timestamp fields.

The candidate is scored later by the builder, on a checkout that is a
descendant of `eacf6aa4c` with the fixes made after this contract, with
procedure `checkout:confirmed_pass` or a successor named then. The author
never scores a candidate and does not tune the set against any checkout: no
case, family or parameter may be chosen or changed after looking at a
baseline's answers, except to repair a malformed case (stated in the report
with a count).

Improvement claim the set is built to test: against `baseline_existing` and
against `baseline_prefix`, the candidate meets more targets, its macro recall
is higher in C1 with a paired 95% interval that excludes zero, and no target
either baseline meets is lost.

## Evaluator

`private/evaluate.py`, run as:

```
<checkout>/.venv/bin/python \
    /home/charlie/hft_research_sealed/eval_v3/private/evaluate.py \
    --checkout <checkout> --procedure <sequential_looks|checkout:NAME> \
    --label <label> [--workers N] [--compare-with <label>]
```

- Asserts that `hft_platform.alpha.outcomes.__file__` lies under
  `<checkout>/src`; refuses a checkout with uncommitted changes under `src/`,
  `research/` or `config/research/` unless `--allow-dirty` (recorded).
- Writes `public/results/<label>/aggregate.json` and nothing else outside
  `private/`: per capability the tables, rates, intervals, targets with met
  flags, trivial baselines, skill, invariants, attainability flags; the
  checkout commit, procedure, dirty flag, evaluator and spec sha256, wall
  time. With `--compare-with`, also the paired difference in macro recall per
  capability against that label (paired bootstrap over cases) and the list of
  targets gained and lost. Per-case detail goes to `private/results/<label>/`.
- Public output never names a family, a parameter, a seed, a per-family
  number or a per-case answer: only classes and published groups.
- Deterministic apart from wall-time and timestamp fields, with any worker
  count.
- Appends one line per run to `public/access_log.jsonl`. Labels starting with
  `baseline` are free; at most 3 other labels per set, a fourth needs
  `--override-budget`, which is recorded.
- Budget: at most 60 minutes wall with 8 workers on this machine, each worker
  under 2 GB.

## Commitment and report

`public/commitment.json`: sha256 of this contract and of every private file
that defines the set, written once the baselines have been scored.

`public/author_report.txt`, in words and class or group counts only: the
classes and published groups of each capability with their sizes; the
numerical criterion for `UNKNOWN` in each capability; the attainability check
per target; the equivalence check of C1; the baseline tables; what in this
contract was ambiguous or could not be implemented and what was done instead;
and a section "What this set cannot show".
