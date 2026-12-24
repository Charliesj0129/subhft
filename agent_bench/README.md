# SubHFT Historical Task Benchmark (HTB)

Real fixes from this repository's history replayed as agent tasks. Use it to
measure whether agent-facing text (AGENTS.md, skills, docs) changes outcomes.

## Task format (`tasks/*.yaml`)

| key | meaning |
|---|---|
| `id` | `htb-NNN-slug` |
| `source_commit` | the historical fix; its `src/` change is reverted on the base |
| `area`, `knowledge` | where it lives; which domain facts it tests |
| `prompt` | symptom-level report; names an interface only when the hidden tests call it |
| `discriminating_tests` | written by `validate --write`: fail on base, pass on the fix |
| `validated_on` | the ref validation ran against |
| `level`, `level_reason`, `history` | difficulty L1-L5 and why; the real history (regressions, failed first attempts) |
| `fix_commit` | final good state when the fix took several commits (default: `source_commit`) |
| `ref: fix` | run on the historical snapshot at `fix_commit`, with the condition's agent text overlaid |
| `probes` | extra hidden tests under `probes/`: historical tests minus names the base cannot have, or static checks |
| `variants` | incomplete or wrong fixes: a real intermediate `commit`, a `show`n first attempt, a `files` subset of the fix, or a `patch` under `variants/` |
| `repeat` | run hidden tests N times; a test passes only if it passes every time (concurrency tasks) |
| `calibration` | written by `validate --write`: hidden+regression score (max 6) for unfixed, each variant and the fix |

`tasks/pending/` holds tasks whose hidden tests import a private name at module
import time; they need an authored public-API probe before they can run.

## Protocol

1. Run `validate [ids] --ref <ref> --workdir DIR --write` to build the base with the fix
   reverted and its tests withheld. The real fix must get all six hidden and regression
   points. The base and every incomplete variant must score below it. A discriminating test
   must fail on the base, pass on the fix and name only missing interfaces the prompt specifies.
   Exported copies omit `agent_bench/`, its contract tests and `docs/agent-harness/`.
2. Write a plan: `[{"id": "run-01", "task": "htb-…", "cond": "A", "ref": "<branch>"}]`.
   Each condition is a branch that differs only in agent-facing text.
   Pre-register conditions, tasks, repetitions and the pruning rule before running.
3. `build plan.json --workdir DIR` — history-free single-commit copies, own venv.
4. Run `run plan.json --workdir DIR --logs LOGS --model MODEL_ID` with the same full model ID
   for both conditions. The driver disables WebSearch, WebFetch and MCP.
5. `score`, `audit` (text opened, skills invoked, paths outside the copy, cost),
   `judge-packet` (shuffled anonymous diffs for a blind judge), `summarize`.

Score (10): hidden discriminating tests 5, other withheld tests still passing 1,
static checks on changed files 1, own test fails on base and passes after 1,
blind judge 2. Pruning rule: keep the larger text set only if its median beats
the smaller set's by >= 2 points (`prune_decision`).

`tasks/pool/` holds validated tasks outside the current ten; `tasks/pending/` tasks that cannot yet be probed
without prescribing their design.

## Compare existing scores offline

    python agent_bench/stats.py A B scores.json
    python agent_bench/stats.py A B score-A.json score-B.json

The first form reads HTB's score map. A solve requires all hidden and regression points.
The second reads two lists of runs with an arm and a boolean solved verdict. It preserves
each recorded verdict. Use `--metric auto` for HTB's eight automatic points.

The report gives B minus A, averaging repeats within each task before averaging tasks.
Wins, ties and losses count tasks. The two-sided sign test ignores ties. The 95% bootstrap
interval resamples task pairs with a fixed seed. Identical differences give `null` because
resampling them cannot estimate uncertainty. Small samples can hide large differences.
Compare the run IDs to the plan first. The command rejects unmatched tasks, unequal
repetitions within a pair and infrastructure failures. It cannot see omissions from both
arms. Keep the pre-registered decision rule.

`audit` records the tools listed at startup, hook events, permission denials and total
turns. Check that the task can exercise the intervention. A read-only plan cannot show
whether a lint rule prevents faulty code. Score such a rule on executable examples and
valid controls, then measure solving separately on fresh tasks with the rule enabled.
