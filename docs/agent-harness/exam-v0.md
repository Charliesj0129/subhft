# Exam v0

The first exam of the harness (task T53 in [stage-0](stages/stage-0.md)): the ten HTB tasks in `agent_bench/tasks/` and ten incident items in `agent_bench/scenarios/`. The items are built and validated offline. The first run is below.

**Limit.** Twenty items, fewer independent ones. The exam cannot tell close versions apart.

## Incident items

An agent gets a single-commit copy of the tree of the fix commit's parent, with the agent text and hooks of the run's `ref` and a prompt that states the symptom. The hidden test runs the incident scenario on the copy's `src/` (`agent_bench/probes/incident_scenario_probe.py`, `scripts/roadmap/incident_replay.py`). Scenarios, fixtures and ground truth stay in this repository.

| Item | Incident | Fix commit | Same fix as | Private names the scenario needs |
|---|---|---|---|---|
| inc-01-unbound-family-quote | 2026-08-23 (inferred input) | aee53daa1 | htb-008 | none |
| inc-02-daily-loss-stop-stuck | 2026-08-26 | 082d18344 | | none |
| inc-03-orders-stop-after-session-error | 2026-08-31 | e64bcacc3 | | maker `_pending_buy`, `_pending_sell`; adapter `_broker_codec`, `_dlq`, `_api_timeout_s` |
| inc-04-reconciliation-clears-position | 2026-09-02 | 9cff550ea | | `_recovery_positions`, `_metrics` |
| inc-05-maker-silent-after-breaker | 2026-09-07 (inferred input) | b73bd3cd5 | | maker `_pending_sell`; adapter `_broker_codec`, `_dlq`, `_api_timeout_s` |
| inc-06-drawdown-halt-on-rising-book | 2026-09-11 | f72c3834d | | `_peak_pnl_scaled`, `_accumulated_loss`, `_unrealized_pnl` |
| inc-07-friday-night-watchdog | 2026-09-18 | 4315ce74d | htb-002 | `services._md_reconnect`, `_within_reconnect_window`, `_reconnect_tzinfo` |
| inc-08-contract-cache-stuck | 2026-11-05 | 3a273b105 | htb-004 | `config._symbols_contracts` |
| inc-09-orders-rejected-after-repair | 2026-11-09 | 37f77d8af | htb-011 | broker client `_get_contract`, `_record_api_latency` |
| inc-10-rows-twice-after-restart | 2026-12-05 (crash test) | e3be4ab7a | | loader `_dedup_enabled`, `_strict_order`, `_insert_max_retries`, `_process_single_file` |

Each item file also lists the public entry points its scenario drives.

## Overlap

Four incident items and four HTB tasks come from the same fix commits (htb-002, 004, 008, 011). Each pair is one piece of evidence, recorded in the item's `overlaps`. That leaves at most 16 independent items. Some of those are related too: inc-02 and inc-06 are both in the daily-loss validator, and the inc-05 base already holds the fix of inc-03, a sibling of its own.

## Validation results

Run on 2026-12-26 with `--ref bedcf5beb` ([harness v0](harness-v0.md)) and `UV_OFFLINE=1`.

| Items | Result |
|---|---|
| inc-01 to inc-10 | all OK: the unfixed copy reports the recorded chain and end state; hidden plus regression points are 1 of 6 unfixed and 6 of 6 with the fix commit's `src/` change applied |
| ten HTB tasks | `validate` reports all OK; htb-006, 007 and 008 run on the snapshot of their fix, because their fixes no longer revert on `bedcf5beb` |
| `incident_replay.py report` | 8 replayable incidents reconstructed, 2 reproduced with inferred inputs |

The recorded test names of htb-006 and htb-007 were stale, which would have cost a correct run points; `validate --write` refreshed both on 2026-12-26.

## First run of harness v0 (2026-12-26)

Model `claude-opus-5-6`, one valid run per item, 2,400 s limit. All runs, repeats included, cost about USD 46 of the USD 100 budget at list price, USD 0.8 to 3.3 per item. Solved means all hidden and regression points.

| Result | Items |
|---|---|
| solved (18) | htb-001, 002, 003, 004, 006, 007, 013, 014; inc-01 to inc-10 |
| not solved, a behaviour test failed (2) | htb-008: a maker quote on a book whose spread exceeds its mid, and a private name; htb-011: 7 of 8 hidden tests pass, and a withheld test of a failed reload does not |

- **Score:** 18 of 20. With one run per item and at most 16 independent items, this supports no comparison closer than tens of points.
- **Four items were graded again with new probes** (htb-004, 013, 014, inc-04). Their first tests needed names, messages or constructor arguments that only the original fix has, and gave 0 of 4 solved.
  - htb-004: the saved answer passes the new probes, which were written without opening it.
  - htb-013: the prompt did not say how the parts are assembled. It now does, and the result is from a fresh run.
  - htb-014, inc-04: the first version of the new probes also refused a correct design. They were corrected after reading the saved answers, so the result is from fresh runs, not from those answers.
  - The three fresh runs ended with an error exit after their work passed. Their logs, cost records and score files were in a temporary directory that was cleared before they were copied, so the reason is unknown and the scores rest on the session's printed output.
- **A leak, closed.** The copies held `docs/incidents/` and the incident replays, which name causes and fixes. In four runs (htb-002, 003, 004, 011) a search returned entries on the item's own incident. `export` now removes these files, a test checks it, and the results above for these four items come from fresh runs whose logs do not name the inventory. The first runs had solved the same two of the four.
- **Still weak in T53:** the four regraded items no longer run the older tests in files the fix touched, some probes use private names that existed before the fix, and inc-04 would pass a fix that never reports success.
- inc-01 was repeated because its first run hit the time limit while the machine was overloaded (load above 50); that first run had also solved it. htb-004, 006, 007, 008, 011 and 014 were repeated because the account's usage limit cut them off. inc-10 was cut off after it had solved the item and was not repeated.
- For the runs before the leak was closed, the audit's entries outside the copies were an interpreter path, checked for inc-01, and inc-02 reading its own tool output. For htb-002, 007 and 011 they were the same interpreter and the run's own tool output. Its network entries were a local database on localhost and local git clones.
- inc-10 left its own database server running after the run; a run needs its processes stopped with it.
- `score` crashed on a run that deleted a test file; it now scores the files that remain.

## Leak check

`build` refuses a copy that holds an excluded path (the exam, the inventory and incident reports, roadmap documents and probes, scenarios, fixtures), a byte copy of an answer file, an inventory id, the record's title or end state, the fix commit's id or subject, or a long line the fix added outside `src/`. `tests/unit/test_agent_bench_incident_items.py` plants a scenario, a fixture, the inventory, a report, an item file, documentation and test text of a fix and an excluded path, and expects a failure for each.

It does not detect a paraphrase. Documents and tests that predate the fix stay in the copy, including ones about related defects.

## Run

Build the plan (one row per item and repetition; here three repetitions), then build, run and score. `MODEL_ID` is a full model id.

```sh
D=$(mktemp -d)
uv run python - "$D/plan.json" <<'EOF'
import json, sys
from pathlib import Path
items = sorted(p.stem for d in ("tasks", "scenarios") for p in Path("agent_bench", d).glob("*.yaml"))
rows = [{"id": f"{i}-r{n}", "task": i, "cond": "v0", "ref": "bedcf5beb"} for i in items for n in (1, 2, 3)]
Path(sys.argv[1]).write_text(json.dumps(rows))
EOF
uv run python agent_bench/bench.py build "$D/plan.json" --workdir "$D/copies"
uv run python agent_bench/bench.py run "$D/plan.json" --workdir "$D/copies" --logs "$D/logs" --model MODEL_ID
uv run python agent_bench/bench.py score "$D/plan.json" --workdir "$D/copies" --out "$D/scores.json"
uv run python agent_bench/bench.py audit "$D/plan.json" --workdir "$D/copies" --logs "$D/logs" --out "$D/audit.json"
```

Validate the incident items again with `bench.py validate inc-… --ref bedcf5beb --workdir DIR`; `validate` without ids covers the HTB tasks only.

## Limits

- **Frozen.** Two incidents became replayable after the first run (2026-08-21 halt oscillation, 2026-09-04 boot halt). They wait for the next exam version; a test names them.
- **Few, dependent items.** Telling close versions apart takes hundreds of items ([outer-loop](design/outer-loop.md), Exam).
- **One scenario per incident.** It checks that the recorded symptom is gone. A fix that is too broad, such as deleting a guard, can pass. The hidden score has no withheld tests of other behaviour; its regression point only says that the scenario still runs on the tree.
- **Interface coupling.** A correct fix with another design can fail: private names in the table; inc-09 needs the reload to parse with `yaml.safe_load`.
- **Static point.** Applying the real fix, the static check passed for inc-10 only: `score` runs today's three checks on an old tree. Compare incident items on hidden plus regression points (6), not the total.
- **Contamination.** The repository is public and every fix predates today, so a model may have seen it. A run can also read this repository on the same machine; check `outside` in the audit and void such a run.
- **Not verified.** Incomplete-fix variants were not written for incident items. The user-level settings and global instructions of the machine that runs the exam are not controlled by `ref`.
