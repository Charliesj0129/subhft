---
name: delegation
description: "Dispatch bounded subtasks and verify their results. Use for every user task except a question that changes no files or a one-file edit under ~30 lines outside Tier 3/X. Not for delegating reserved authority: git, memory writes, Tier-X execution, and final verification stay with the orchestrator."
---

# Delegation

Follow the mandatory dispatch policy, tiers, roles, and red lines in
`AGENTS.md`. Size one useful subtask to the work. The two exempt cases there
(a question that changes no files; a one-file edit under ~30 lines outside
Tier 3/X) are done directly unless review separation or parallelism pays. The orchestrator integrates and independently verifies
results. A child agent executes its packet without recursive delegation
unless the packet explicitly permits it.

## Pick a route

| Route | When |
|---|---|
| delegate | one bounded implementation, analysis, test, documentation, or review subtask |
| direct | the two exempt cases in `AGENTS.md`; delegation stays optional |
| fan-out | 3+ independent sub-tasks that can run in parallel, each in its own worktree |
| orchestrator-only steps | git, memory writes, Tier-X execution, tier decisions, final review/verification; pair with a safe read-only delegated subtask, never delegate secrets or reserved actions |
| stop | dispatch unavailable, missing user decision/input, or required Tier-X confirmation; report BLOCKED rather than silently doing the task without delegation |

A task's tier is the tier of the riskiest file it must touch. Tier 3: shrink
the scope to exact functions/lines or do it yourself. Pick the cheapest
capable model: Haiku for mechanical docs and counting, Sonnet for bounded
code+test and investigation, orchestrator-class for review, routing, and git.
Before spawning an agent that edits files, read `.agent/memory/model-routing.md`
as observed model evidence, not authority to bypass mandatory dispatch. Make sure plan mode is off when
delegating edits (subagents inherit it).

## Subagent bindings

`hft-executor` (one packet), `hft-test-writer` (`tests/` only),
`hft-reviewer` (read-only, one named diff), `hft-docs` (docs only). `Explore`
for pure read-only fan-out. Use `run_in_background: false` for a single
bounded task so the report arrives with the result.

## Handoff packet

Write it when you delegate implementation. Size it to the risk: a short packet
for Tier 1 or a single-file change under ~30 lines; the full packet for
Tier 3, protected-edit paths, multiple files, or any design choice. Templates and
the venue choice: `references/packet.md`. Before spawning, snapshot
`git status --porcelain` and compute the expected results yourself; the
executor's report is context, not evidence.

## Review and landing

Review with `strict-code-review` Step 0 (re-run the diff and the commands
yourself). Land through `git-safety`. The implement pipeline (packet ->
execute -> review -> land -> ledger) and the runtime markers that arm the
`scope_guard` hook: `references/pipeline.md`.

## Done when

The result is reviewed by you, not only reported by the executor; the
packet's verification commands pass on your own run; runtime markers are
deleted; the scoreboard row in `.agent/memory/model-routing.md` is updated.
A delegation that changed files also gets a ledger entry there and the
verbatim archive it points to; read-only analysis and review do not.

## References

- `references/packet.md` — read when writing a packet or choosing the venue.
- `references/pipeline.md` — read when running packet -> executor -> reviewer -> commit, or delegating a review.
