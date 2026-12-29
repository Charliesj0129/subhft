# Layer 4: outer loop and verifier

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## What it changes

- The inner loop (Layer 1) does tasks. The outer loop improves the harness: it finds in the ledger where correctness or cost is lost most, proposes a change, verifies it on the exam, and keeps or rolls it back by the trade-off rule.
- **May change:** start-package content and order, tools, memory triggers, which model does which task type, budgets, swarm parameters.
- **Needs the owner:** everything judge-class (checks, tests, reference version, exam, guards, thresholds), acceptance conditions, money-class rules, red lines, and the trade-off rule itself.
- Cost falls mainly through rule 2.
- Product-side hill climbing is used only on signals a machine measures, such as latency, throughput and memory, with replay output unchanged. Fact: `scripts/benchmark_gate.py` exists and #819 made the harness verify benchmark evidence. Talk: the XLA optimisation pipeline kept human approval.

## One round

1. The program picks the largest loss in the ledger as the target. An agent does not pick: it would pick easy ones (talk: Cursor's agents made only small, safe changes).
2. An agent proposes one change and states which metric should move, by how much, and what could get worse.
3. The program runs old and new on the exam with the same items and budget; the trade-off rule decides, and the paired counter-metric must not get worse.
4. Kept or rolled back, the result goes into the ledger; a rollback also goes into the rejections.
5. A kept change is later compared on real tasks by merge-month cohort. If the exam said better and real tasks got worse, the exam is not representative and is fixed (judge-class).

- One change per round, so that effects can be attributed.
- The outer loop has its own budget, and its cost counts in the cost per correct task.
- Three rounds in a row without improvement pause it for the owner.

## The exam

- **Sources:**
  - project history: the code before a fix, a task card that only describes the symptom, and as answer the fix, its tests and the sibling list. Fact: 10 of the 65 records in `docs/incidents/incident_inventory.yaml` replay today (`scripts/roadmap/incident_replay.py`, `scripts/roadmap/incident_scenarios/`), and `agent_bench/tasks/` holds ten tasks, two at each of five levels;
  - mutations of the kinds that really happened, planted in today's code;
  - correct changes, to measure false blocks;
  - research: planted true signals and traps. Not read yet: `research/registry/capability_worlds.py` and `research/tools/synth_lob_gen.py`.
- Answers stay outside the workspace, and part of the items rotate.
- Hidden tests drive public entry points rather than private names, and the judge runs code. Fact: in the Haiku study several failures were interface-only, and a judge that did not run code gave the top grade (2 on a 0 to 2 scale) to 45 of 60 runs ([htb-haiku-2026-12-10.md](../htb-haiku-2026-12-10.md)).
- **Contamination:** the repository is public, so past fixes may be in a model's training data. Prefer items after the model's training cutoff, fresh mutations and private incidents, and report old and new items separately; a large gap means contamination. Fact: in the same study one task's answer leaked through a document left from the fix commit (htb-013).
- **Size:** 8 items cannot tell versions apart (earlier analysis: 6 of 8 with tools and without). Telling 90% from 95% at the usual 95% confidence and 80% power takes about 430 items per version when the versions run different items, fewer when both run the same items. Models vary from run to run, so an item runs more than once.
- **Two stages to save cost:** a small set screens and the full set confirms. Changes to checks need no model runs; they are run on mutations and historical errors.
- Items retire when their code is removed (fact: 2 inventory records are marked as code removed) or when their answer has entered memory through real work.

## Who verifies the judge

- **A permanent red team,** using another vendor's model, tries to get wrong changes past the judge. Each success is a judge miss and gets a check (rule 1).
- **Checks pass mutation tests:** each catches the mutations of its class; a check that catches nothing is redundant or broken.
- **Spot audit:** a sample of tasks judged correct goes to a deep independent review (another vendor's model, and the owner for money-class) to estimate what the judge misses before live trading finds it. The sample size waits for the baseline.
- **Real outcomes check the judge:** a live incident or a statement mismatch is a judge miss, traced to the question of the five that should have caught it.
- **Changing the judge** needs the owner's approval, proof that known errors are still caught, and a false-block rate no worse. The judge's code must equal main to be used. Fact: the bar-study judge already refuses held-out reads while it differs from `origin/main` (`research/bar_study/judge.py:225`).
- **Shadow mode first.** The judge starts in shadow mode in [stage 1](../stages/stage-1.md): its verdicts are recorded beside the owner's, and merges go through today's process. It binds level by level only after [stage 5](../stages/stage-5.md) has measured its catch rate, joint miss and false-block rate. Money- and judge-class verdicts bind last and still need the owner.

## Model changes

- The whole exam is rerun, and which model does which task type is measured again.
- **Slimming:** harness parts are removed group by group and the exam rerun; parts whose removal changes nothing go. Parts added for an old model's weakness often only cost money later. Fact: the ablation already deleted agent text that showed no measurable gain ([ablation-2026-12-09.md](../ablation-2026-12-09.md)).
- The ledger records each task's model version, so cohorts compare.
- A new training cutoff moves the line between old and new exam items.

## Order of automation

1. Now: the owner approves every change.
2. Later: harness changes that are not judge-class and pass the exam under the trade-off rule are adopted automatically, reported, and reversible by the owner.
3. Last: product auto-merge opens level by level, only after that level's measured error rate is shown below target over enough tasks, watched together with the revert rate (talk: about 0.5%). Money- and judge-class never auto-merge.

## Baseline

- The goal needs today's two numbers: the cost per correct task and the error rate after merge. Neither exists. Earlier analysis has only pre-merge numbers: 25 of 107 PR CI runs red; 4 of 15 self-declared completions wrong.
- Task T01 computes them with the definition in [correctness.md](correctness.md), read-only, from git history (a fix that is fixed again is charged to the original change), CI records and agent run records (tokens and cost). A program computes; the owner spot-checks. It starts only when the owner says so.
- Live outcomes alone prove slowly: if today's error rate after merge were 10%, the target of 0.1% would take about 3,000 tasks in a row without an error to show. So the exam's catch rate leads, and real-task cohorts have the final word.
- **Harness v0.** Before anything changes, today's harness is recorded as version 0 (T52) and run on a first small exam built from existing material (T53), so that every later version is compared with the same starting point ([stage 0](../stages/stage-0.md)).
