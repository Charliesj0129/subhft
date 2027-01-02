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
To be added.
