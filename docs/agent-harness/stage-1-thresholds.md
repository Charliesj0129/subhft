# Stage 1 exit thresholds (proposal, 2026-12-26)

Part of the [agent harness](README.md). [Stage 1](stages/stage-1.md) needs these numbers from the owner. The agent proposes them; they count once the owner accepts them.

| Exit number | Threshold | Why |
|---|---|---|
| tasks measured | at least 20 submitted cards, 5 of them known-wrong on purpose | fewer cannot show any of the shares below |
| claim accuracy | at least 80% of submits confirmed; an unverified submit counts as not confirmed (owner, 2026-12-29) | the earlier note of 4 wrong in 15 (73%) has no record behind it, so this is a target, not a comparison |
| shadow verdicts matching the owner's | at least 90% of the tasks the judge settled and whose code the owner read; no case at all where the judge accepts and the owner says wrong | the second kind lets errors through; the first only costs time. Counting rule approved by the owner on 2026-12-26 |
| settled tasks whose code was read | at least 10 (adopted by the owner on 2026-12-27) | without a minimum, a judge that leaves nearly everything unverified would pass on a handful |
| tasks left unverified | reported, no threshold | until T12 a card needs a sibling list from the owner to be settled |
| drift rate | at most 10% of cards hold an unrelated change, and every planted one is flagged | |
| guard false-block rate | at most 5% of blocks, both known false blocks gone | measured from the log of T14 |
| owner's minutes per task | median at most 10, at most 5 approvals a day | main took 77 changes in 30 days, about 2.6 a day |

Smallest difference that counts: 5 percentage points for shares and 20% for minutes. With 20 cards one card is 5 points, so these numbers show large faults only.
