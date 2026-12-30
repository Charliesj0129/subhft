# Layer 1: the loop and its harness

Part of the [agent harness design](../README.md), which explains the marks (Fact, Earlier analysis, Talk, Inference, Proposal).

## Loop and environment

- The existing Claude Code and Codex loops are used as they are. The harness adds four things: the environment, the task card, four commands and hooks. One task runs in one worktree.
- The worktree holds no keys, has no broker connection, cannot start live mode and cannot read sealed research data. An agent cannot push to main or merge; it can only submit.
- **Discussion mode** is switched by the owner only. While it is on, the harness blocks file writes and command execution, except read-only lookups the owner approved. A correction such as "only discuss, do not implement" is enforced by the environment, not remembered by the agent. Fact: `.claude/hooks/scope_guard.py` already denies edits outside a delegation allowlist; it runs on Edit, Write and NotebookEdit, not on shell commands (`.claude/settings.json`).
- **Guards may block too much, but:**
  - a block says what to do instead, for example "search the code directories only";
  - every false block is counted and becomes a guard test in both directions: what should be blocked still is, and what should pass does;
  - loosening a guard is judge-class ([correctness.md](correctness.md)) and needs the owner; an agent never works around one.
- Observed during the design discussion, not reproduced: guards blocked two harmless kinds of command, a `|` inside quotes and search exclusion patterns that named secret files (the latter by `.claude/hooks/red_line_guard.py`).

## Task card

| Field | Written by | Rule |
|---|---|---|
| Task text | the owner or the judge program | an agent cannot open or split a card |
| Acceptance conditions | the agent drafts; frozen before work starts | money- and judge-class: the owner approves; other levels: another model checks them against the task text and the owner can veto; anything ambiguous is asked before work starts |
| Level | program | estimated when the card opens, recomputed at submit from the files actually changed |
| Standing conditions, required situations | program | looked up from the level and the files |
| Budget | program | token and time caps |
| Progress | program, from fixed fields | state of each acceptance condition, evidence locations, owner decisions, open questions, last rounds ([memory.md](memory.md)) |
| Out-of-scope findings | agent | a problem outside the task is written down with its evidence and handed over, not acted on |

The program compares the files changed with the acceptance conditions and flags changes in unrelated places as drift.

## Four commands (names provisional)

| Command | Does | Exists today (fact) |
|---|---|---|
| start package (called `brief` in the discussion) | a program assembles the context: stable parts first, changing parts last; pushes the lessons triggered and the relevant flow-map sections; size cap | nothing assembles a task context. The name `brief` is taken: `scripts/brief.py` summarises command output and keeps the whole output in `.runtime/brief/` |
| `check` | runs the checks related to the change: selected tests, static checks, the sibling-place list; sorts red into product, test, environment and main-already-red | `make check` (since #820 it runs every blocking gate of CI's lint job except the slow test-collection check); `make test-changed` with `scripts/select_tests.py`, and `scripts/base_failures.py`, which marks failures that also fail at the branch point (added in #820: in 6 of 11 sampled runs the model had stashed its work or unpacked the old tree to find out); feedback hooks in `.claude/hooks/` |
| `replay` | replays with the production wiring and symbol data: several symbols, roll days, valuation and stops; output that a program compares before and after; some days unknown to the agent | `make replay` (`scripts/replay_orders.py`) runs one symbol with a symbol file it writes itself (`scripts/replay_orders.py:222`); its fills "say nothing about profit", and gateway, feed watch, reconciliation and recorder are not started (`scripts/replay_orders.py:10`); it prints each order for a reader |
| `submit` | the judge reruns all evidence, recomputes the level, answers the five questions ([correctness.md](correctness.md)) and gives one of four states; out-of-scope findings go to the ledger | no judge answers the five questions; today there are CI, gates and review |

- Only `submit` is a claim. Runs of `check` and `replay` before it are not scored; they count only as cost.
- The judge's result and reasons are written back to the task card, where the next round or a new agent sees them.
- An agent that wants to stop without submitting, or with evidence missing, is reminded once; the second time it is let go and the task is marked unverified (decided earlier).
- Until the judge is verified in [stage 5](../stages/stage-5.md), it runs in shadow mode: its verdicts are recorded beside the owner's, and merges go through today's process ([outer-loop.md](outer-loop.md)).

## Submit limits (proposal)

Not yet agreed with the owner.

- Each card has a cap on submits. Every submit is counted, and claim accuracy counts the failed ones.
- A failed submit names the question that failed and the visible evidence. For hidden checks, replay days and tests the agent cannot see, it says only which question failed, never which day or input, so that hidden checks cannot be learned by trial.
- When the cap is reached, the card goes back to the owner with the judge's record.

## Output and waiting

- Long output goes to files; the context gets a summary, the first failure and the file path. Fact: local `make` runs of tests, lint, types and the discipline gate already go through `scripts/brief.py`, which keeps the whole output in `.runtime/brief/` ([layer1-loop.md](../layer1-loop.md), part 5).
- Waiting costs money too: a wait longer than the prompt cache lives makes the next turn read the whole context again. So `check` runs the selected small set first, the full set waits for `submit`, and long commands run in the background.
- Earlier analysis: agents spent 78 to 86% of their run time waiting for commands; the median green CI run took 22.4 minutes.

## Flow map

- Generated by a program from the production wiring, not written by hand. For each component: inputs, outputs, shared resources, standing conditions, the checks that cover it and the situations it must have met.
- The start package pushes the relevant sections; question 4 ([correctness.md](correctness.md)) uses it to find sibling places.
- A generated map also shows wiring forks, such as `make replay` building components itself (`scripts/replay_orders.py:281`) instead of through `src/hft_platform/services/bootstrap.py`.
- Fact: `docs/feature-map.md` is a hand-written map; `make agent-docs-check` checks that its paths exist and that each `path.py::Name` on it is still defined (`scripts/check_agent_docs.py:126`). Whether the generated map replaces it or feeds it is decided in T12.

## Decided earlier, unchanged

- The bash feedback hook: write the rule first, then list the places; free checks run before a rule goes live.
- The nightly run is split in two halves.

## Metrics

| Metric | Counter-metric |
|---|---|
| cost and rounds per correct task | the error rate must not rise |
| claim accuracy: share of submits the judge confirms (earlier analysis: 4 of 15 self-declared completions were wrong) | not raised by submitting less |
| share of time spent waiting | not lowered by running fewer checks |
| drift rate | out-of-scope findings really handed over |
| guard false-block rate | blocks that should happen still happen |
