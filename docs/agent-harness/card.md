# Task card

Part of the [agent harness](README.md); task T07 of [stage 1](stages/stage-1.md). The card is described in [loop.md](design/loop.md). On 2026-12-29 at 14:28 the owner answered "照建議，繼續跑" (go on as advised) to a list that named the fields and the approvers below; nothing shows that they read this page.

- Program: `scripts/harness_card.py`; tests: `tests/unit/test_harness_card.py`.
- Fixed fields: the `cards`, `findings` and `minutes` ledgers of [ledgers.md](ledgers.md), in the private store.
- Drafted fields: `.runtime/harness/<task>.card.json` in the task's worktree, not committed.

## Fields

| Field | Written by | Kept in | Rule |
|---|---|---|---|
| task id, task text | owner | `cards` | written once, at opening |
| planned files (scope) | owner | `cards` | paths or patterns (`*` within a folder, `**` across folders) |
| parent | program | `cards` | set by `split` |
| base commit | program | `cards` | `HEAD` of the worktree at opening |
| level, judge mark | program | `cards` | estimated from the scope, recomputed from the changed files; never goes down |
| budget: minute cap, thousand-token cap | owner | `cards` | recorded only; nothing enforces it; 0 means none |
| acceptance conditions | agent | card file; frozen copy and hash in `cards` | see below |
| open questions | agent | card file | |
| approvals and vetoes | owner, or model where allowed | `cards` | name the digest, level and judge mark covered |
| changed files at each recompute | program | `cards` | |
| out-of-scope findings (finding, evidence) | agent | `findings` | |
| owner's minutes | owner | `minutes` | whole minutes; entries are summed |

Not written yet: the state of each acceptance condition, evidence locations and last rounds (the judge, T10). `standing_conditions` and `required_situations` are reserved for money-class cards and refused until stage 3. The `tasks` ledger is not written by this program.

## Who approves acceptance conditions

The rule is question 1 of [correctness.md](design/correctness.md).

| Level of the card | Approves | Owner |
|---|---|---|
| money | owner | approves |
| judge-class, at any level | owner | approves |
| data, operations, other | another model, against the task text | can veto at any time |

On top of that rule:

- After an approval or a veto, only the owner approves. So a changed condition always comes back to the owner, also at the low levels.
- An approval covers one set of conditions at one level. Freezing a different set voids it, even if the old text is then restored. A higher level, or a new judge mark, needs a new approval by the approver of that level.

`approve --by model` records a model's approval, and like every approval it is refused inside an agent session. Before any approval a second model reads the frozen conditions and every hole it names is answered: [second-reader.md](second-reader.md).

## Commands

```bash
card() { uv run python scripts/harness_card.py --root /path/to/task/worktree "$@"; }
card open T1 --text "..." --file docs/a.md --file 'tests/unit/test_a*.py'   # owner
card split T1 T1a --text "..." --file docs/a.md                             # owner
card freeze T1                  # after writing the conditions into the card file
card show T1                    # conditions, holes and their answers, level, approval, frozen digest
card answer T1 1 --condition 2  # close hole 1 with a condition added for it, or --why-not "..."
card approve T1 --digest 0123abcd                                           # owner, after show
card veto T1 --why "..."                                                    # owner
card recompute T1               # at submit: level and drift; exit 1 on drift or no approval
card finding T1 --finding "..." --evidence path:line
card minutes T1 15                                                          # owner
```

The owner should run these from a checkout the agent does not edit, with `--root` naming the task's worktree. `submit` (T10) is to call `recompute`.

**Level.** [levels.md](levels.md) computes it. The table of the working tree and the table of the base commit are both applied and the higher result counts, so a change to the table cannot lower its own card.

**Drift.** Every path changed since the base commit, committed or not, including deleted files, both names of a rename and new untracked files, must match the scope. If `main` is merged into the task branch after opening, the files it brings are reported too.

**Freezing before work starts** is not enforced: the program does not check that nothing had changed when the conditions were frozen.

## What is refused, and what one account cannot refuse

Inside an agent session (`CLAUDECODE` set) the card program and the ledger program both refuse opening, splitting, approving and vetoing a card, and recording minutes. This stops mistakes, not intent.

**"owner" in the ledger is the name of a role, not proof of a person.** Until 2026-12-29 a model outside an agent session also ran the owner's commands (open, approve, submit), on the owner's word. The ledger holds 45 approvals up to that day, all by "owner", and cannot tell who typed them; 4 of them (S1-Q10B, S1-Q11B, S1-Q12B, S1-Q05B) are from after 2026-12-28 21:52 Taipei time, when the owner had handed the approving to that model. For the other 41 it is not known here. Do not take any of the 45 for a person who read the conditions.

A process running as the same user can still:

- unset `CLAUDECODE` and run any owner command, including an approval under either name. Agents that do not set it, other vendors' included, are not recognised at all;
- change `harness_card.py`, `harness_ledger.py` or `harness_level.py` in a checkout the owner later runs;
- change the store itself; [ledgers.md](ledgers.md) lists what `verify` then detects;
- hide a change from drift and level: an ignored file, a line in `.git/info/exclude`, or `git update-index --assume-unchanged`;
- record false findings, or freeze conditions nobody asked for. A frozen set is not approved, and a recorded level can only raise the card's level.

Real refusal needs a second account that owns the store and runs these programs, which is not set up.
