# ADR-012: The bar-study gate answers three questions, not one

## Status
Proposed (2027-01-03). Changes `config/research/bar_study/rules.yaml` and `research/bar_study/judge.py`. The plan below was
committed before any number of the new gate was computed; results are added under "Measured results".

## Context
25 studies were judged and 25 failed. A second judge agreed on all of them, so the arithmetic is right. Two things are wrong
with the gate itself.

- **One FAIL for three findings.** A premise that is false, a premise that is true but smaller than its cost, and a
  premise that five years cannot decide all read `DISCOVERY GATE: FAIL`.
- **The strictness sits where nothing is at stake.** A held-out PASS only admits a strategy to forward testing on simulated
  orders, yet each read must reach p < 0.05 / 40 and a Sharpe of 1.5. On planted answers a rule needed a true Sharpe of 2.1 to
  2.2 to pass both stages four times out of five (round 7 of the strategy search, 2027-01-02).

The best of the 25 has 0.29 after cost. No change considered here could let one of them through, and none is made for that.

## Decision rule, fixed before the simulation
`research/tools/bar_gate_oc.py` draws daily results with a known answer and applies the old gate and a grid of new ones.
Five years and a half of discovery days (1375) and 970 held-out days, independent of each other.

1. **Redundant.** A condition of the discovery gate is dropped when leaving it out raises the share of every false family that
   passes both stages by less than 0.1 percentage points.
2. **Choice.** Of the grid, take the setting with the lowest true Sharpe that passes both stages with 80% chance, averaged over
   the seven true families, among those that hold all four limits:
   - a rule that earns exactly its cost reaches forward testing in at most 0.2% of single tries;
   - were all 26 reads left spent on the best of 20 worthless variants each, at most 0.3 of them in total pass;
   - a rule whose real cost is half as large again as assumed, and which then loses, passes at most 5%;
   - a rule that worked on discovery days and is dead afterwards passes at most 2%;
   - a rule with twenty trades, rare heavy losses and no edge passes at most 0.2%. *Added after a trial run with 4,000 draws: no
     false family had few trades, so nothing could show whether a floor on active days is needed. The grid now tries 20, 30 and 60 days.*
3. **The bar for anything beyond forward testing does not move:** the old held-out numbers stay, under the name `strong`.
4. **Premise.** The answer `supported` may be wrong in at most 6% of draws without an effect, `refuted` in at most 6% of draws with
   an effect worth having.

Reported without a limit: a seller of insurance whose crash has not happened yet. No rule that reads the sample can see it.

## Measured results
`python -m research.tools.bar_gate_oc --draws 20000`, plan committed in `e4c4573a7` and `d84bfcae6`, before the run.

**What the rule chose:** discovery Sharpe 0.75, above zero at 1.5 times the cost, 30 trading days; held-out p below 0.01, above
zero at 1.5 times the cost, 15 trading days.

| | Old | New | `strong` |
|---|---|---|---|
| true Sharpe that passes both stages 4 times in 5, mean of seven families | 2.17 | 1.66 | 2.05 |
| a true 1.0 passes both | 5% | 27% | 10% |
| a true 1.5 passes both | 33% | 71% | 43% |
| a true 2.0 passes both | 71% | 94% | 79% |
| earns exactly its cost, one try | 0.0007% | 0.045% | 0.006% |
| best of 20 worthless variants | 0.03% | 0.75% | 0.19% |
| ... in all over the 26 reads left | 0.01 | 0.20 | 0.05 |
| real cost half as large again | 0% | 0.8% | 0% |
| dead after the discovery days | 0.12% | 1.0% | 0.12% |
| a crash that has not come yet (no limit set) | 3.8% | 6.9% | 4.4% |

The price of the change is in the lower half: in the worst case, a research that only ever fits noise sends one worthless rule
to forward testing in about five such programmes, where the old gate sent one in a hundred.

**Which conditions did nothing.** Leaving one out of the old discovery gate:

| Condition | Largest rise of a false family | Decision |
|---|---|---|
| Sharpe of each half above 0 | 0.002 points | dropped; still printed |
| Sharpe without the best 5 days above 0 | 0.000 | dropped; still printed. Five windfall days alone cannot reach a Sharpe of 1 |
| 60 trading days | 0.000 | 30; the old floor cost rules that trade rarely 0.3 of Sharpe and stopped nothing |
| doubled cost above 0.5 | 0.24 | kept as 1.5 times the cost above 0; it is the only one that sees an understated cost |
| held-out Sharpe of 1.5 next to p < 0.05 / 40 | the two ask for the same | one of them stays, p |

**Real bars.** Coin-flip rules with a planted drift on the real discovery bars, 60 seeds a size (200 in round 7). Passing both 4
times in 5 takes 1.70 daily, 1.82 weekly, 1.81 held from week to week, 2.10 for fifteen minutes; before it was 2.23, 2.10, 2.19
and 4.34. Without drift 3 of 240 pass the discovery gate and none the held-out one.

**Premise.** 12,000 draws a family. Without an effect, `supported` in 0.1% to 6.2%; with an effect worth having, `refuted` or `too_small`
in 4.6% to 5.3%. The limit of 6% is missed by 0.2 points for sellers of insurance (`few_big_losses`), so read their `supported`
with care. Rules that hold for days at little cost often get `cannot_tell`: five years and a half do not decide them.

**The 25 old studies, judged again afterwards.** This is hindsight, not new evidence, and nothing changes: all 25 still fail the gate.
Their premises: 19 refuted, 4 too small (all four sell options around midday: the effect is real, about 1.4, and its cost is five
times as large), 2 cannot tell (reversal after settlement).

## The same questions for seconds
`research/tools/tick_study.py` judges TXF on quotes and trades by the second with the same premise. Its discovery days are 2026-01-26 to
2026-08-31, 117 sessions with data; the days from 2026-09-01 are sealed and are not exported. So few days show only strong effects,
and the floor is stated as p < 0.04, what 0.75 is worth on 1375 days. **Both periods lie inside the held-out window of the bar study:**
nothing learned from seconds may shape a bar strategy, and the two searches are run by separate agents.

## Consequences
- Every study counts in `tried`, also those of an older judge; the 25 old ones must be run again before they count as studies.
- Two distinct studies with a refuted or too small premise close a mechanism; five are no longer needed.
- A held-out PASS is a weaker statement than before. Anything beyond forward testing asks for `strong` or new days.
- `active_days` counts days with a trade, so a rule that holds for months can miss the floor although its days are many.
- Not done: the rule for reading forward days, and Gate A to F of the maker lane, which this ADR does not touch.
