# SubHFT agent harness

A harness dedicated to this repository: the environment, checks, judge, memory and outer loop around the agents that change it, and a research side that runs agent swarms to look for strategies. Agreed with the owner topic by topic; status 2026-12-30. The pages describe the plan; the programs of stage 1 follow in PRs of their own, and nothing of the harness blocks a merge.

## Goal and the rule for trade-offs

- **Goal:** the cost per correct result and the failure rate both fall to 1% of today's, and the research side can run large agent swarms that look for strategies. [Stage 0](stages/stage-0.md) measures today's two numbers; the first measurement is in [baseline.md](baseline.md).
- **Priority:** correctness, then model cost, then time.
- **Trade-off rule:** when correctness drops, roll back, however much it saves; when correctness rises, keep, even if it costs more; when there is no difference, compare model cost, then time.

## How to read

Every statement is agreed design unless it carries one of these marks:

- **Fact:** checked in this repository; the path is given.
- **Earlier analysis:** measured during the design discussion; its method and raw data are not in this repository yet, and task T01 re-derives it ([open questions](design/open-questions.md)); the first attempt is in [baseline.md](baseline.md).
- **Talk:** from talk transcripts the owner shared; not verified.
- **Inference:** reasoned from code or numbers, not run.
- **Proposal:** not yet agreed with the owner.

## Documents

| Folder | For |
|---|---|
| [design/](design/) | what the harness is and why: [kernel](design/kernel.md), [loop](design/loop.md), [determinism](design/determinism.md), [correctness](design/correctness.md), [reference](design/reference.md), [research](design/research.md), [memory](design/memory.md), [outer loop](design/outer-loop.md), [open questions](design/open-questions.md) |
| [stages/](stages/) | what to do, in order; each stage is self-contained for an agent |
| [quality/](quality/) | product code-quality items, handed to the trading code and done inside the stages: Q01 to Q14 |
| [baseline.md](baseline.md) | the first measurement of today's numbers (task T01) |

Earlier records: [layer1-loop.md](layer1-loop.md) (the inner loop of one session, 2026-12-23), [ablation-2026-12-09.md](ablation-2026-12-09.md) (agent-text ablation) and [htb-haiku-2026-12-10.md](htb-haiku-2026-12-10.md) (Haiku by task level), both pre-registered.

## Stages

Each stage builds one harness capability and uses it at once on product quality items, which become its first real tasks. Before a stage starts, the owner sets thresholds for its exit numbers. A stage is done when its tasks and items are all accepted and the numbers reach the thresholds; when they do not, work stops and the plan is reconsidered before the next stage.

| Stage | Harness tasks | Quality items | Exit numbers |
|---|---|---|---|
| [0](stages/stage-0.md) measure today | T01, T51 to T54, T20 | [Q13](quality/Q13.md) inventory | today's error rate and cost per correct task, or why not yet; harness v0 on exam v0 |
| [1](stages/stage-1.md) non-money tasks through the loop | T02, T05, T13, T14, T19, T07, T08, T10 in shadow mode, T11 | [Q05](quality/Q05.md), [Q10](quality/Q10.md), [Q12](quality/Q12.md), [Q11](quality/Q11.md) tool | claim accuracy, shadow verdicts matching the owner's, drift, false blocks, owner minutes per task |
| [2](stages/stage-2.md) replay that can be trusted | T12, T06, T16, T17, T18, T09, T15 | [Q06](quality/Q06.md), [Q08](quality/Q08.md), [Q09](quality/Q09.md) | identical replay twice; the 2026-12-22 error caught; share of incidents replay reproduces |
| [3](stages/stage-3.md) money-class work through the judge | T03, T04, T21 to T25 | [Q07](quality/Q07.md), [Q03](quality/Q03.md), [Q01](quality/Q01.md), [Q11](quality/Q11.md) condition | standing conditions catch their historical errors; approvals per day |
| [4](stages/stage-4.md) reference version and statement | T26 to T28 | [Q02](quality/Q02.md), [Q04](quality/Q04.md) | method-independent layer matches recorded days; daily calibration runs |
| [5](stages/stage-5.md) verify the judge; first real effect | T29 to T32 | exam items from stages 1 to 4 | catch rate, joint miss, false blocks; harness v0 against now on error rate and cost per correct task |
| [6](stages/stage-6.md) memory | T33 to T36 | lessons from the quality work | recurrence; memory on the exam |
| [7](stages/stage-7.md) outer loop and routing | T37 to T39 | routing of quality task types | cost per correct task against v0, error rate not worse |
| [8](stages/stage-8.md) research swarm | T40 to T49 | [Q13](quality/Q13.md) exposure, [Q14](quality/Q14.md) | questions answered per cost; false discoveries; swarm against one agent |
| [9](stages/stage-9.md) engineering swarm | T50 | quality items on separate components | error rate with parallel work against one writer |

Stage 5 is the first point where the effect is measured against harness v0. Without an improvement at equal cost, stages 6 to 9 do not start.
