# ADR-010: one drawdown definition for the maker lane

## Status
Accepted by the owner on 2026-11-16 ("我接受你的建議", answering the proposal to
have Gate C's core drawdown check use the `max_drawdown` sub-gate's definition).
Implemented on branch `fix/maker-core-drawdown`, not merged. The threshold
(`max_drawdown_pct`, maker 15 in `vm_ul6_strict_v2`) does not change.

## Context
Two checks read the same threshold with two formulas.

- The sub-gate `max_drawdown` takes the daily rows, builds the running sum, and
  divides the largest fall from a running peak by the highest peak the series
  reaches.
- The core check `gate_c.max_drawdown` took `MakerEngine`'s `max_drawdown`:
  equity starting at 0.0, each fall divided by the running peak at that moment,
  floored at 1e-9.

```
MakerEngine._run_series (before)
  equity = [0.0, d1, d1+d2, ...]
  dd = (peak - equity) / max(|peak|, 1e-9)      X peak is 0 until the first gain
       day-1 loss of 10 pts  -> 1e10
       +5 then -100          -> 20.0 (2,000%), whatever follows
            |
            v
  gate_c.max_drawdown <= 0.15, blocking         (never reached again: PASS)
```

Found on 2026-11-16 in two exploratory runs of `c17_tmf_frontmonth_native_maker`
on real data (ADR-009, "Measured on real data"), which reported 1.5e12 and
1.8e14. Simulated with the old formula on i.i.d. normal daily PnL, an honest
maker passes the core check 0.1% of the time at an annual Sharpe of 3, 2.6% at
6, 17% at 10 and 52% at 16, whatever the number of days; the sub-gate passes
45%, 99%, 100% and 100% of them at 250 days
(`~/hft_research_evidence_trial/drawdown_formula_check.py`). The core check is
blocking, so a maker PASS was close to unreachable through the real engine. The
capability benchmark and the sealed sets v1 and v2 leave the core checks out and
could not see it.

## Decision
One definition, in one place: `hft_platform.alpha.stats.drawdown_share_of_peak`
(largest fall of the running sum of the daily rows, over the highest peak of
that sum). The sub-gate, `MakerEngine.max_drawdown` and therefore
`gate_c.max_drawdown` all use it.

- Never above zero: `inf`. There is no peak to take a share of. The core
  check reports this as a FAIL with `unbounded: true`, not as a missing value.
- No days: 0.0 (`gate_c.has_fills` reports an insufficient sample, so the
  run cannot pass).
- Otherwise the share, compared with `max_drawdown_pct / 100` as before. The
  engine reads its daily rows as the sub-gate does: one value per date, in
  date order.

The two checks differ in one case. For a run that was never above zero and did
not fall further after its first day (`-100, +1, +1`), the sub-gate reports
INSUFFICIENT_SAMPLE ("not measurable") and the core check reports FAIL.
Neither lets the run pass and neither can KILL. The engine reports `inf`
rather than a not-a-number for it because other readers compare the stored
number with a ceiling (`paper_trade_batch`: `abs(drawdown) > max`), and a
not-a-number passes every such comparison.

The sub-gate's results do not change (same arithmetic, moved into the shared
function; the reviewer compared 60,030 inputs, 20,010 series in three row
shapes each, and found 0 differences).
The engine's number changes for every run. The taker lane is not touched.

## Consequences
- The two checks now measure the same thing for a maker run, so the core check
  adds nothing the sub-gate does not say. It stays: removing a gate is not what
  was decided.
- Under verdict rules v2 both are robustness gates: they block a PASS and
  cannot KILL. The fix therefore cannot turn a KILL into anything; it removes a
  block on PASS.
- That block is removed for more than the 1e9 artefact. The denominator moves
  from the peak at the time of the fall to the highest peak of the whole run,
  so a real fall from an early peak weighs less once the run has earned more:
  `+100, -30, +1000` was 30% (FAIL) and is 2.8% (PASS). In 20,000 simulated
  250-day runs (i.i.d. normal, mean 3, sd 10) 18,132 move from FAIL to PASS on
  this check, and 11,087 of those had an old value below 1e6, i.e. a fall
  measured against the running peak rather than a value blown up by the floor.
  This is what "use the sub-gate's definition" means; no run moves from PASS
  to FAIL except through the never-above-zero rule.
- Recorded maker runs carry the old number in `max_drawdown`. Defect
  `maker-core-drawdown-running-peak` in `config/research/defects.yaml` marks
  them stale (`evidence audit-stale`). Legacy record on 2026-11-16: one maker
  run under `research/experiments/runs`, which shows the artefact and had other
  failing checks as well. The evidence root holds no governed maker run.

## Known limits
- The running sum starts at the first day's PnL, not at zero (the sub-gate's
  existing rule). A loss on the first day that the run recovers from is not
  counted as a fall: -10 then +100 has a drawdown of 0, where a curve started
  at zero would give 10 over 90; `-1000, +1100, +10` has a drawdown of 0 where
  a curve started at zero gives 909%. The old core check failed that run, for
  the wrong reason. Starting both checks at zero would count it and would only
  tighten them; it changes the sub-gate's numbers, which was not part of this
  decision. Open question for the owner.
- The share is taken over the final peak, so the same fall weighs less the
  longer a profitable run continues. That is the sub-gate's registered meaning
  of the 15%.
- The simulation behind the pass rates draws i.i.d. normal days; it shows the
  size of the artefact, not the pass rate of real strategies.

## Evidence
- `tests/unit/backtest/test_maker_drawdown_share_of_peak.py`: the definition,
  the engine through its real day accounting (only the order simulation
  replaced), parity with the sub-gate on the same days, and the core check.
  With the old formula put back in memory, 14 of its 33 tests fail; seven
  other in-memory mutations (run order, fall tested before the peak, a
  missing peak read as zero, and others) each fail at least one.
- Independent review (2026-11-16): the sub-gate refactor is behaviour-
  preserving; the review found the never-above-zero case reported as 0.0, the
  date-order gap and the understated consequence above, all addressed here.
