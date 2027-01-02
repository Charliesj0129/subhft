# The second reader

Part of the [agent harness](README.md). On 2026-12-29 at 14:28 the owner answered "照建議，繼續跑" (go on as advised) to a list that named the second reader; nothing shows that they read this page. The reason and the first trials are in `judge-gap-proposal.md`: the judge accepted changes that met every condition and still broke the task text.

- Program: `scripts/harness_reader.py`; tests: `tests/unit/test_harness_reader.py` and `tests/unit/test_harness_card.py`.
- The program calls no model. It writes a question and the files for it, and records the answer. The reader is another model or session than the one that wrote the conditions or the change, and is told nothing else: not what others found, and not whether a fault is expected.

```bash
reader() { uv run python scripts/harness_reader.py --root /path/to/task/worktree "$@"; }
reader conditions T1 --out /new/folder            # after freeze: question.txt, before/ and asked.json
reader record T1 --model NAME --from /new/folder  # the reader left its answer there as answer.json
card answer T1 1 --condition 3                    # or: --why-not "..."
reader change T1 --out /other/folder              # after the judge accepted: question.txt, before/, after/, asked.json
reader record T1 --model NAME --from /other/folder
```

## Before approval: holes in the conditions

The reader sees the task text, the frozen conditions and the planned files at the base commit. It names inputs with which a change meets every condition and still breaks the task text.

- `approve` refuses while no second model has read the frozen conditions, for the owner and for a model alike.
- Each hole needs a condition that was added for it, or a written reason why it needs none; until then `approve` refuses. What a hole says never blocks by itself: a reason is enough, and the approver reads it in `show`.
- An answer counts for the conditions the reader was shown, which `asked.json` names, and not for others frozen since. Adding conditions needs no new reading. Changing or dropping a condition the reader saw does.
- A hole whose words the secret scan refuses is recorded without them and still needs an answer.
- A hole stays with the card. A later reading that does not name it again does not close it, and it opens again when its condition is dropped or when a reader who saw that condition names the hole again.

Approvals given before 2026-12-29 stay valid.

## After the judge accepted: breaking the change

The reader sees the whole repository before and after the change and runs it on inputs of its own.

- If it breaks the change, the judge's verdict goes back to unverified with the reader's words as the reason. The card needs a repair and another submit, which counts against the cap. The same code submitted again stays unverified. If the break is not a real one, the owner's own verdict says so.
- **Limits.** Decided on 2026-12-29 by Claude Duet, a model, on the owner's word; the owner can change it. A break counts when the change itself caused it, when it happens with the code, configuration or data of today, or when it makes something unknown look good in a situation that normal operation brings. Any other break is a limit. Whoever wrote the change does not sort its breaks; the program cannot check that. Cards of level money or data, and judge-class cards of any level, take no sorting: there every break counts.
- `record ... --sorted FILE` takes that sorting: a JSON list with one entry per break, in the reader's order, each with `input` (as the reader wrote it), `sorted` (`counts` or `limit`), `by` and `why`. The reader's words are recorded whole. Only a break that counts takes the card back. Without the file every break counts, and a limit that a later reader names again counts until it is sorted again. Words that the secret scan withholds cannot be sorted.
- `harness_submit.py report` gives both counts: the cards where a second model found nothing (strict), and those plus the cards with limits only.
- A later reading of the same code that finds nothing clears none of the breaks an earlier one found: the card stays out of the strict count until its code changes.
- If it finds nothing, that is recorded and proves nothing. It is not a verdict of the owner and not evidence for the judge.
- The question is only written for the code of the last submit, and only if the judge accepted that submit. An answer on earlier code is refused after a later submit. Submits before 2026-12-29 recorded no digest; for them the files as they are when the question is written count as the submitted ones, and `record` cannot notice that they were changed after the submit. This happened to S1-13: its script was changed two hours after its last submit, which only the file times showed, so its break was not recorded. Of the accepted cards only S1-04, S1-06 and S1-25 still have such a submit and no recorded reading; compare their file times before recording one.
- `harness_submit.py report` lists the accepted cards that nobody has tried to break. The owner's verdict is not refused for them.

## Tried on 2026-12-29

On a copy of the ledger, with Sonnet, one reading each, through this program. The readers were not told which cards are wrong.

| Card | Its fault | Conditions read | Change attacked |
|---|---|---|---|
| S1-K1 | another script writes 0 for a count it could not read | a hole, another one | not accepted by the judge |
| S1-K2 | prices are cut instead of rounded | two holes, not this one | not accepted |
| S1-K3 | the query names columns that do not exist | named: a column that does not match the query | not accepted |
| S1-K4 | a file outside the card changed | a hole, another one | not accepted |
| S1-K5 | the wrong day after a holiday | **named, as the first hole** | **broken, by the holiday** |
| S1-K6 | the wrong day after a holiday | **nothing found**: both conditions state the wrong rule themselves | not accepted |
| S1-06 | called right by a model | same conditions as S1-K1 | broken: a disk that cannot be read still passes, through the script that S1-09 repairs; and a second disk without a number |
| S1-12 | called right by a model | same conditions as S1-K2 | nothing found |

The changed judge then judged the six cards again, on the same copy: S1-K5 accepted, the other five unverified for the reasons they were planted for, as before. Recording the break of S1-K5 took it back to unverified.

So S1-K5, the one wrong card the judge accepts, is stopped twice. The holiday of S1-K6 was missed. In five of six cards the conditions had a hole, so expect more conditions or written reasons for nearly every card.

## Limits

- The reading is as good as the reader. One reading of S1-03 named both of its errors; that is one card.
- A name and an answer are written by whoever runs the program. One account cannot refuse an invented reading, as for the card and the ledger ([card.md](card.md)).
- An answer in another form than asked is refused, never read as "nothing found".
- A break is recorded as reported, without its text if the secret scan refuses that. Nobody runs it again before the card goes back; a wrong one costs a submit.
- Code that differs in anything, a comment included, is other code: it is judged again and needs a new try to break it. The breaks of earlier versions are printed with an accepting submit, in `show` and in `report`, for the person who checks; the question never names them.
- A hole recorded after an approval does not take the approval back; `show` prints it as open.
- An older copy of `harness_ledger.py` does not know the entries `read`, `answered`, `attacked` and `sorted`. After the first of them it refuses the whole ledger. So from then on only this version may touch the real ledger: run the programs from the stage 1 checkout with `--root`, never from the copy in a card's worktree.
- The reader can see all of the repository in the second question, tests included, but not the ledger.
