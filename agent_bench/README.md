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

1. `validate [ids] --ref <ref> --workdir DIR --write` (calibration: the score must order unfixed < every variant's score < fix) — build base (fix reverted,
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

`tasks/pool/` holds validated tasks outside the current ten; `tasks/pending/` tasks that cannot yet be probed
without prescribing their design.
