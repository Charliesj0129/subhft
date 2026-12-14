# ADR-008: PASS protocol v1 — a sample PASS is provisional until confirmed

## Status
Proposed (2026-11-15). Builds on ADR-005 and ADR-007. Changes no gate threshold, floor, profile
or verdict rule. Not wired into Gate C runs or promotion yet (see "Not done").

## Context
ADR-007 fixed the KILL side of the strict Gate C judge and measured the PASS side on a sealed
set authored by Codex: a quarter of no-edge worlds passed on one honest submission, half of the
best-of-100 projects passed, a third of no-edge projects passed at some look when the judge
looked eleven times. Verdict rules v2 did not change any of this and could not: a PASS is the
statement "every blocking gate passed on this sample", and two things make a sample pass
without an edge that lasts:

- **selection**: the candidate was kept because that sample looked good;
- **repeated looks**: the judge was asked until one look passed.

Neither is visible inside one judge call. Both are properties of how the judge is used on a
candidate over time. A declared trial count does not close the gap either: with 100 trials
declared, the profile's deflation only halved the best-of-100 pass rate on the first dev set
(ADR-007 work, exploratory), and a count that the researcher reports can be wrong.

## Decision

### 1. Certification is a state over looks, not one verdict
`src/hft_platform/alpha/pass_protocol.py` (pure, versioned `PASS_PROTOCOL_VERSION = "v1"`)
turns the looks at one registered candidate into a certification. A look judges every day up
to its day.

```
 OPEN --whole PASS--> PROVISIONAL --whole PASS + persistence + selection--> CONFIRMED
   |                       |
   +----- whole KILL ------+--> KILLED            (CONFIRMED and KILLED are final)
```

- A whole-sample KILL (verdict rules v2) is final.
- The first whole-sample PASS is only PROVISIONAL.
- It is CONFIRMED at a later look when all three hold at that look:
  1. the whole sample still passes;
  2. **persistence**: the days after the provisional PASS (at least 40) have a mean daily net
     PnL above zero at one-sided 99.5%, Student-t with the standard error widened for serial
     correlation over max(5, sqrt(n)) lags, and the last 40 of those days have a positive mean
     on their own;
  3. **selection**: if data already existed when the candidate was registered
     (`registered_day > 0`), the days after registration pass the judge on their own.

Condition 2 answers repeated looks: the days after the provisional PASS did not trigger it.
Condition 3 answers selection: days after registration cannot have been used to choose the
candidate, so they carry the whole bar; evidence from before registration may be all luck.

### 2. The registration day is the system's own record
`registered_day` is the number of trading days that already existed when the candidate was
registered. It is not self-reported and it has no default. This is how the trial count becomes
something the system knows instead of something it is told: the protocol does not need the
number of trials, only the day after which no trial could have looked.

### 3. What does not change
Gate thresholds, the blocking list, the profile, `derive_verdict`. A judge PASS keeps its
meaning (this sample passes every blocking gate); what changes is that it is not a
certification.

### 4. Choices and their reasons
- 99.5% per look for persistence: same level and reason as a KILL (ADR-007). At 97.5% a
  zero-mean i.i.d. series passed at one of nine looks 7.5% of the time; at 99.5% it is 1.6%
  (simulation, 20,000 series).
- The recent-days condition: without it a loss that set in late was averaged away by the days
  before it (review finding; with it, "edge to day 150, then a loss of the same size" passes
  4% at day 180 and 0% at day 200).
- Persistence asks for a positive mean, not the whole bar, when nothing existed at
  registration. Requiring the whole bar on the later days for every candidate cut the share of
  meets-bar projects confirmed inside 250 days to 76% on exploratory dev numbers.
- A KILL is not asked to repeat at the next look: that lowered kill power below its floor on
  exploratory dev numbers (78.8%).

The level, the 40 days and the structure were chosen on the dev set `judge_oc_v2`, which the
builder designed. They are tuning choices of the builder and are not evidence.

## How it is judged
- Dev set `config/research/capability/judge_oc_v2.yaml` (spec sha256 `73fe2532...`), targets
  written before any PASS-side procedure existed; family parameters chosen after exploratory
  probes (disclosed in the spec header). 17,400 projects of 250 days.
- A sealed set at project level, authored by Codex under
  `docs/research/2026-11-15-sealed-judge-evaluation-contract-v2.md`. The v1 sealed evaluator
  calls the judge once per world and cannot score a procedure.

## Measured results

### Dev set `judge_oc_v2` (not independent), commit `039290bc9`, clean tree
Same judge (verdict rules v2), two procedures on the same projects. Scope: maker lane,
sub-gates and `derive_verdict` only, synthetic round-trip results, no core checks.
Output: `~/hft_research_data/capability/judge_oc_v2/039290bc9_confirmed_pass/`
(`summary.json` sha256 `91fe9a61...`). No INVALID in 145,186 judge calls; nothing decided at
40 days. The baseline columns are identical to a separate baseline-only run at `3762bfb38`.

| Target (pre-registered) | Bound | sequential_looks | confirmed_pass |
|---|---|---|---|
| T1 visible no-edge project ends in PASS | <= 1% | 67/3000 (2.23%), not met | 10/3000 (0.33%, upper 0.61%), met |
| T2 best of 100 concealed visible no-edge variants ends in PASS | <= 5% | 1070/1800 (59.4%), not met | 64/1800 (3.56%, upper 4.51%), met |
| T3 meets-bar project ends in PASS by day 250 | >= 80% | 1135/1200 (94.6%), met | 1006/1200 (83.8%, lower 81.6%), met |
| T4 meets-bar project ends in KILL | <= 1% | 6/1200 (0.50%, upper 1.09%), not met | 6/1200 (0.50%, upper 1.09%), not met |
| T5 pathological no-edge project ends in PASS | <= 1% | 164/3000 (5.47%), not met | 12/3000 (0.40%, upper 0.70%), met |
| T6 visible no-edge project ends in KILL by day 250 | >= 80% | 2479/3000 (82.6%), met | 2496/3000 (83.2%), met |
| T7 hidden no-edge project ends in PASS 20+ days after its loss onset | <= 1% | 62/3000 (2.07%), not met | 47/3000 (1.57%), not met |

Targets met: 2 of 7 -> 5 of 7. The dev bar (all seven) is not met.

Reported without a target:
- Hidden no-edge projects (the loss lies mostly outside a sample of this length) end in PASS
  in 1655/3000 (55.2%) under sequential looks and 938/3000 (31.3%) under the protocol; the best
  of 100 from a pool that contains them in 598/600 and 366/600. **Not provable from results
  alone**: while the loss has not happened inside the sample, a rule that reads the sample
  cannot tell these from a real edge.
- Positive edge below the bar ends in PASS in 712/2400 -> 378/2400.
- Cost: the median PASS day of the two meets-bar families moves from day 80 to 180 and from
  day 60 to 120; judge calls per project roughly double.

What is not met and why:
- T4 is inherited from the sequential KILL of verdict rules v2 (the same six projects in both
  columns); the protocol neither causes nor fixes it.
- T7: 35 of the 47 are one family (regimes of about 120 days), and in 23 of those the project
  began in the losing regime, left it within days and then ran in the winning regime for months.
  The target counts from the first loss day ever. It stays as registered and stays failed; the
  sealed contract v2 states a different, narrower target for the same concern and says that it
  was written after this failure was seen.
- Truth labels: only 2 of 10 positive-edge families are `meets_bar`; 4 are `boundary` because
  `monthly_distribution` (largest drawdown against the average month) fails more often the
  longer the sample, here 20,000 days. T3 and T4 therefore rest on 1200 projects from two
  families.

### Sealed set v2
Appended once it exists.

## Consequences
- Pros: selection and repeated looks stop producing certified PASSes at the rates measured in
  ADR-007 (on the dev set); the registration day replaces a self-reported trial count.
- Cons: a certified PASS takes about twice as long; candidates registered on existing data need
  at least 60 further trading days; 16% of meets-bar projects are still open at day 250.
- Known limits, kept:
  - the persistence confidence is per look, not for the whole sequence of looks;
  - on a zero-mean series smoothed over 10 days the persistence test passes 8% of the time on
    40 days and 2-4% on 100-190 days (simulation); more lags did not help. The whole-sample
    judge and, for registered-late candidates, the fresh-days judge are the other lines;
  - with `registered_day == 0` an edge that decays to "positive but below the bar" can be
    confirmed;
  - losses outside the sample (tail events, regime changes after the horizon) are not
    detectable here and need evidence of another kind (mechanism, stress days, live
    monitoring after promotion).

## Not done
- No integration: Gate C runs do not record looks, candidates are not registered in the
  evidence root, promotion does not ask for CONFIRMED. The integration must store the protocol
  state durably per candidate (a rebuilt state forgets a KILL and restarts the looks), give
  `registered_day` on the same trading-day axis as the run's daily rows, compute each piece of
  evidence on exactly the window the protocol names, and carry the registration day over when
  a candidate is re-registered under a new id.
- The taker lane, engines, data and costs are outside both benchmarks.
- The fix commit `039290bc9` was not re-reviewed by an independent reviewer.
