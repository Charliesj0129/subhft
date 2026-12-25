# Research: three zones and the swarm (Layer 2)

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Three zones

- **Exploration zone:** free code; the agent may look at data first; failures cost nothing; results are leads only.
- **Confirm zone:** rules frozen, one test per idea, sealed data the agent cannot see; the only answers are holds, does not hold and cannot be decided. A read is charged before it runs, so a timeout or crash still uses it. Evidence only from the judge's own rerun.
- **Paper trading:** new trading days after the rules froze.
- The significance threshold depends only on the confirm budget, never on how much was explored.
- Exploration is judged by whether a question got an answer, not by performance.
- **Research correctness:** the share of released conclusions whose performance on new days falls inside a range the program computed beforehand.
- **Traps and answers:**
  - loopholes in the backtest engine, the largest: a second, independently written fill calculation in the confirm zone, calibrated with real fills;
  - look-ahead: rerun on cut data;
  - inferring sealed data from answers: three answers only and a fixed number of reads;
  - data already seen: the exposure ledger (below);
  - a lazy "no lead": the smallest detectable effect is stated and verified by planting (below);
  - too few samples: "cannot be decided";
  - permanent rejections: a stated scope, reopenable;
  - judging by wins and losses.
- Fact: the bar-study judge already works like a confirm zone. Each held-out read must reach p below family error ÷ maximum reads (`research/bar_study/judge.py:247`, `config/research/bar_study/rules.yaml`); a read is written to the ledger before its verdict (`research/bar_study/judge.py:241`); the verdict row holds no numbers, only whether the study passed (`research/bar_study/judge.py:248`); near-copies of opened strategies are refused (`research/bar_study/judge.py:257`); look-ahead is checked on cut data (`research/bar_study/judge.py:169`); each ledger line carries the hash of the one before (`research/bar_study/judge.py:91`); and held-out reads are refused while the judge differs from `origin/main` (`research/bar_study/judge.py:225`).
- It differs from this design in four ways: exploration is limited to mechanisms already written in `config/research/bar_study/program.yaml` (`research/bar_study/judge.py:193`); there is no "cannot be decided", only pass or fail; the strategy file runs inside the judge's process (`research/bar_study/engine.py:48`), which "stops accidents and shortcuts, not an account that sets out to read the files" (`research/README.md:35`); and there is a single fill calculation.

## The swarm (Layer 2)

### When to use one

- Only when the work splits into independent parts that a program can judge separately. Talk: 16 agents could build a compiler in parallel because GCC served as the oracle that sent failures to different places; 20 equal agents in Cursor's flat swarm behaved like two or three and made only small, safe changes.
- A swarm must first beat a single agent on the same budget and exam: no more false passes, more true signals found. Talk: multi-agent work costs about 15 times the tokens of a chat.
- Not standing: each agent does one task card and ends; all state is in the ledger.
- Budgets are enforced by a program: token and time caps per card and a daily total; work stops when they are spent.
- The scheduler only starts the existing Claude Code or Codex in the Layer 1 environment.

### Research roles

| Role | Who | May | May not |
|---|---|---|---|
| Scheduler | program | allot slots and budgets, dedupe, close directions, write the ledger | |
| Planner | a model, vendors in turn | propose directions and split them into answerable questions | change budgets or thresholds, touch sealed data |
| Explorer | a cheap model, one per direction | write any code in the exploration zone | touch sealed data, see other directions' leads, write the ledger |
| Refuter | another vendor's model | look for flaws in a lead: look-ahead, costs, data errors, concentration in a few days, an effect already known; a flaw counts only when the program reproduces it | decide whether a lead holds |
| Judge | program | rerun; decide in the confirm zone | |

- The owner approves the total budget and the search map, approves every confirm-zone read and can veto directions.
- Agents never talk to each other, only through the ledger. The confirm zone gives every agent only holds, does not hold or cannot be decided.
- Explorers can be cheap models: the program guards correctness, so a cheap model only lowers efficiency, compared as questions answered per cost. This requires the isolation described below.
- How the ledger is stored and summarised is in [memory.md](memory.md).

### Scale without false discoveries

- **One confirm ledger for the whole swarm.** If every agent had its own budget, ten agents would have about ten times the chance of a false discovery. Fact: the bar-study threshold divides the family error by its own configured maximum of reads (`research/bar_study/judge.py:247`). Held-out reads by the bar-study judge and by the candidate loop both go to one access ledger, `ledger/holdout_access.jsonl` under the evidence root (`src/hft_platform/alpha/evidence.py:519`, called at `research/bar_study/judge.py:242` and `research/candidate_loop/runner.py:581`), but an exploratory read is not recorded when that root does not exist (`src/hft_platform/alpha/evidence.py:535`).
- **So a bigger swarm does not give proportionally more confirmed strategies.** It buys breadth and better leads; confirmed results are limited by the reads a sealed period allows and by new data, which grows by one day per day. How new days are split between paper trading and new sealed periods is open.
- **Sealed data is physically isolated.** The judge runs under another account or in a container whose data explorer processes cannot read, and strategies run in the judge without network or file writes. An accidental read is rare for one agent, but tens of thousands of runs make it certain. Fact: the strategy file runs inside the judge's process today (`research/bar_study/engine.py:48`).
- **Exposure ledger:** for each data period, which tools, agents, memory summaries or live trading have seen it; seen data is for exploration only. A model's training data counts too: a model roughly knows what markets did before its training cutoff, so days after the cutoff are the cleanest. Fact: the bar-study held-out period runs from 2023-01-01 to 2026-12-24 (`config/research/bar_study/rules.yaml:7`), and the candidate loop's split, 2026-01-26 to 2026-06-04 (`config/research/candidate_loop/split_definition_v1.yaml:5`), lies inside it. Inference: the days of live trading and the recordings `make replay` reads lie inside it too. How much a model's training data matters here is not measured.
- Only the program writes the ledger, and numbers are always rerun by the program.

### Many different directions

- **Search map:** the program keeps a table of instrument × data granularity × holding time × mechanism × maker or taker. Each cell is untried, exploring, lead, no effect (with the smallest detectable effect), cannot be decided, or reopened. Progress of wide exploration is map coverage, not the number of agents. The owner approves the cells.
- **Half the slots go to untried cells,** chosen at random by the program, not by a model. The other half goes to directions with open questions, capped per direction and never allotted by backtest performance. No data can set the best share, since confirmed results may come a few a year, too slowly to tune by; half wastes at most half the slots, and the swarm can never all crowd into known directions.
- **Dedupe by behaviour, not text:** directions whose signals or trades correlate highly count as one, so that splitting one idea wins no extra slots. Fact: the bar-study judge refuses near-copies by correlation (`research/bar_study/judge.py:257`); the candidate loop dedupes by a hash of the formula (`research/candidate_loop/runner.py:95`); inference: a hash sees how a formula is written, not what it does.
- **Agent count is reported beside the number of independent directions.** When the second falls far below the first, the swarm is crowding one path.

### Against laziness and shared errors

- **"No effect" states the smallest effect it could detect.** The program plants a signal of that size into a copy of the exploration data and reruns the explorer's own analysis; if the signal is not found, the answer goes back.
- **A backtest loophole infects the whole swarm:** every agent "finds" strategies through it. So the confirm zone has a second, independently written fill calculation, and when a loophole is found, every conclusion released since it appeared is judged again.
- **A direction closes after two rounds without a new answer,** only within its stated scope, and can reopen.
- **Three rounds in a row without a new answer anywhere** pause the swarm for the owner.

### Engineering swarm

- By default one writer per task, plus another vendor's model as checker (veto only) and the permanent red team.
- Tasks on different components may run in parallel with one writer per component at a time; merges queue and pass the judge one at a time.
- Splitting one large task across several writers waits until the reference version and replay can locate errors to components. Until then, money- and judge-class tasks run one at a time.
- A cheaper model takes over a task type only when its measured error rate on the exam, by the definition in [correctness.md](correctness.md), is not worse.

### Compared with what exists

- **Fits:** a local Codex review skill (not in this repository) can serve as the other vendor's checker.
- **Differs (inference):** local agent settings (not in this repository) limit how many subagents run at once and how many may use the largest model, so a large swarm cannot run inside an interactive session and needs a scheduler outside it, with its own budget.
- **Differs:** those rules choose a model tier by kind of work, Haiku by default, not by measured error rate. Fact: no run used a skill in the two Haiku studies (0 of 42 runs that had skills available), and under the minimal agent text Haiku solved 6 of 6 L1 runs but 1 of 18 runs at L3 to L5 ([htb-haiku-2026-12-10.md](../htb-haiku-2026-12-10.md)).
- **Differs:** the candidate loop marks families with a high survival rate, a high IC or near misses "amplify" (`research/candidate_loop/governor/signals.py:107`) and asks the model to vary parameters around near misses (`research/candidate_loop/governor/brief.py:59`).
- **Differs:** with three strategy formats, the confirmed version is the research one and the live one is a rewrite. The rewrite counts as the same strategy only if it reproduces the research version's trades on the same data.
