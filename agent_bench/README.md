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

`tasks/pending/` holds tasks whose hidden tests import a private name at module
import time; they need an authored public-API probe before they can run.

## Protocol

1. `validate [ids] --ref <ref> --workdir DIR --write` — build base (fix reverted,
   the commit's tests withheld), run withheld tests on base and on `ref`. A test
   counts only if it fails on base, passes on the fix, and any missing name it
   fails on appears in the prompt. `agent_bench/` and `docs/agent-harness/`
   are stripped from every exported copy.
2. Write a plan: `[{"id": "run-01", "task": "htb-…", "cond": "A", "ref": "<branch>"}]`.
   Each condition is a branch that differs only in agent-facing text.
   Pre-register conditions, tasks, repetitions and the pruning rule before running.
3. `build plan.json --workdir DIR` — history-free single-commit copies, own venv.
4. `run plan.json --workdir DIR --logs LOGS` — headless `claude -p` (haiku by default;
   no Agent/Web tools, no MCP).
5. `score`, `audit` (text opened, skills invoked, paths outside the copy, cost),
   `judge-packet` (shuffled anonymous diffs for a blind judge), `summarize`.

Score (10): hidden discriminating tests 5, other withheld tests still passing 1,
static checks on changed files 1, own test fails on base and passes after 1,
blind judge 2. Pruning rule: keep the larger text set only if its median beats
the smaller set's by >= 2 points (`prune_decision`).
