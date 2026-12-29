# Stage 2: replay that can be trusted

Part of the [agent harness](../README.md). An agent works through this stage from this file and the design files it names.

**Goal.** replay through the production wiring gives the same result every time and catches the errors of the past. Question 3 for money-class work rests on it.

**Before it starts.** The owner approves the stage and sets thresholds for the numbers under Exit, including the smallest difference that counts as worse or better.

**Read first.** [determinism.md](../design/determinism.md), [loop.md](../design/loop.md), [correctness.md](../design/correctness.md).

## Harness tasks

Task fields: **Does** is what a task delivers; **Accept when** holds conditions fixed now, checked by the judge once it binds and by the owner before that; **Level** is as defined in [correctness.md](../design/correctness.md); **Depends on** names what must be finished first; **Owner** says what the owner decides and the data to bring.

### T12 Flow map

- **Does:** generates from the production wiring, for each component: inputs, outputs, shared resources, standing conditions, covering checks and required situations. It also lists sibling places by the method proposed in [correctness.md](../design/correctness.md).
- **Accept when:** a program generates it and nobody edits it by hand; the same tree gives the same map; it lists every place a shared resource is built outside the wiring (fact: `SymbolMetadata(` is constructed at 10 places in `src/`, [Q07](../quality/Q07.md)); its relation to `docs/feature-map.md` is decided.
- **Level:** judge-class, because question 4 relies on it.
- **Depends on:** T02 (stage 1). Standing conditions and required situations join the map in stage 3 (T03, T04).
- **Owner:** decides whether it replaces or feeds `docs/feature-map.md`.

### T06 Start package

- **Does:** a program assembles the context for a task card: stable parts first, changing parts last, triggered lessons and flow-map sections pushed, total size capped.
- **Accept when:** the same card and tree give the same package; the stable prefix is byte-identical across tasks, so the prompt cache can hit; the cap the owner sets holds; once the exam exists (T29, stage 5), a change to the package is kept only by the trade-off rule.
- **Level:** other.
- **Depends on:** T07 (stage 1), T12. Lessons come with T33 (stage 6).
- **Owner:** picks a name: `brief` is taken by `scripts/brief.py`.

### T16 Every test file in a CI job

- **Does:** a static check that some CI job runs every test file.
- **Accept when:** today's orphans are listed (earlier analysis: 46) and new ones are blocked; old ones are cleared in their own tasks.
- **Level:** judge-class.
- **Depends on:** nothing.
- **Owner:** approves.

### T17 Unreachable resources are environment red

- **Does:** tests, drills and replay report a resource they cannot reach as environment red, and a run that compared nothing as unverified.
- **Accept when:** the drill logs that passed although the ClickHouse login failed (earlier analysis: 4) would now be red; each resource kind has a test.
- **Level:** judge-class.
- **Depends on:** T08 (stage 1).
- **Owner:** approves.

### T18 Input recording and replayable live

- **Does:** every run records hashes of its inputs (code version, configuration, symbol file, data version, package versions), and live inputs and decisions are recorded completely.
- **Accept when:** the judge refuses a run without input hashes; once [Q06](../quality/Q06.md) is done, a recorded live day replays to the same decisions.
- **Level:** operations. Turning recording on in production is the owner's decision.
- **Depends on:** nothing. Replaying live days needs T09 and Q06.
- **Owner:** decides on recording in production. Data: storage and latency cost.

### T09 `replay` on the production wiring

- **Does:** replays recorded days through the production wiring and symbol data, with several symbols, roll days, valuation and stops, and output a program compares before and after; some days are kept from agents.
- **Accept when:** components are built only through the startup wiring (`src/hft_platform/services/bootstrap.py`), never by hand as in `scripts/replay_orders.py:281`; the 2026-12-22 multiplier error put back is caught by the comparison; two runs of the same day give identical output; the hidden days live outside every workspace.
- **Level:** judge-class.
- **Depends on:** T05 (stage 1), for the hidden days. Replaying a recorded live day needs [Q06](../quality/Q06.md).
- **Owner:** approves which days are hidden. Data: run time per replayed day.

### T15 Run twice, quarantine instability

- **Does:** the judge runs tests and replays twice, with another seed or order; a difference is fixed, or registered and quarantined.
- **Accept when:** known unstable cases are found again (earlier analysis: `os.fsync` noise in 9 test functions in 6 files; #820 fixed one such count); the conditions a quarantined test covers show as unverified; the quarantine list only shrinks unless the owner approves an addition.
- **Level:** judge-class.
- **Depends on:** T10 (stage 1).
- **Owner:** approves additions to the quarantine. Data: the extra run time.

## Quality items

Each item becomes a task card and goes through this stage's harness; its result is part of the evidence that the harness works.

- [Q06](../quality/Q06.md) live that can be replayed.
- [Q08](../quality/Q08.md) a replayable catalogue of broker, feed and database failures.
- [Q09](../quality/Q09.md) rehearsal before calendar events.
- every instability that T15 finds: it is fixed as a quality item, or registered and quarantined.

## Exit

The stage is done when every task and item above is accepted and these numbers reach the owner's thresholds:

- the same day replayed twice gives identical output;
- the 2026-12-22 multiplier error, put back, is caught by replay;
- the share of incidents (from T54) that replay reproduces;
- the share of runs whose two results differ.

## Stop and reconsider when

- components that cannot be made deterministic are listed, and money-class tasks that touch them stay unverified; the owner decides whether stage 3 starts with releases for them.

## Owner decisions in this stage

- which days are hidden from agents (T09);
- recording live inputs in production (T18, Q06);
- additions to the quarantine (T15).
