# Ledgers and the private store

Task T05 of stage 1. The program is `scripts/harness_ledger.py`; it is the ledger row of memory.md and also holds the owner decisions.

## Where things are

| What | Path |
|---|---|
| Store | `/home/charlie/hft_harness_private/ledgers/`: `entries/` (one file per kind), `heads/` (one head record per kind), `lock` |
| Backups | `/home/charlie/hft_archive/harness_ledgers/b<number>-<UTC time>/` |

The store and its backups are on the same machine and disk. This protects against a bad write, not against losing the disk.

## Kinds and their fields

An entry holds exactly the fields of its kind. A missing, extra or wrongly typed field is refused. All fields are non-empty text unless said otherwise.

| Kind | Fields |
|---|---|
| `tasks` | `task_id`, `state`, `level` (`other`, `operations`, `data`, `money`), `summary` |
| `verdicts` | `task_id`, `by` (`judge`, `owner`), `verdict` (`wrong`, `unverified`, `provisionally_correct`, `correct`), `reasons` (list of text) |
| `decisions` | `subject`, `decision`, `scope`, `replaces` (may be empty) |
| `guards` | `guard`, `block_id`, `mark` (`false_block`, `correct_block`), `note` |
| `exposure` | `period_start`, `period_end` (`YYYY-MM-DD`), `seen_by`, `purpose` |
| `cards`, `findings`, `minutes` | see card.md |

The program adds the number, the time, the hash of the entry before and the entry's own hash.

## Commands

Run from the checkout. `--store DIR` and `--archive DIR` go before the command and are for trials.

```bash
uv run python scripts/harness_ledger.py init                        # once; refused if the store or a backup exists
echo '{"task_id":"T05","state":"open","level":"operations","summary":"ledgers"}' \
  | uv run python scripts/harness_ledger.py append tasks
uv run python scripts/harness_ledger.py verify
uv run python scripts/harness_ledger.py backup                      # verifies first
uv run python scripts/harness_ledger.py restore /home/charlie/ledger-restore
```

Exit code 0 means done, 1 means refused or a broken chain, 2 means bad arguments or a store that cannot be read or written.

## Daily verification and backup (the owner installs it)

Nothing is installed by this change. After the program is on `main`, run `init` once, then add this line with `crontab -e`:

```cron
17 6 * * * cd /home/charlie/hft_platform && /home/charlie/.local/bin/uv run python scripts/harness_ledger.py backup >> /home/charlie/hft_archive/harness_ledgers.log 2>&1
```

`backup` verifies every chain first, so this one line does both. A failure is only written to the log: nothing sends an alert.

## What verify detects

| Change | Detected by |
|---|---|
| an entry edited, removed, reordered or cut short | the hash chain |
| the last entries removed, or entries added by something else | the head record |
| entries and head record rewritten together | the last backup, for entries it holds |
| a ledger or head file missing, or an unknown file in the store | the file list |

An append that was interrupted between the entry and the head record is told apart from a foreign entry, because the head record names the entry before it is written. `verify` warns and the next append repairs it. A half-written last line, as a power cut could leave, fails `verify`; restore the last backup.

Once the chain is broken, `append` and `backup` refuse. So a backup never replaces a good one with a shorter or changed chain, and no backup is ever overwritten.

## Restore

`restore DEST` verifies the last backup (or the one named after `DEST`), copies it into the new folder `DEST` and verifies it there; `DEST` then works as a `--store`. Entries written after that backup are lost. To put it into service, the owner keeps the broken folder and moves the restored one into its place:

```bash
cd /home/charlie/hft_harness_private
mv ledgers ledgers.broken
chmod u+w /home/charlie/ledger-restore/ledgers
mv /home/charlie/ledger-restore/ledgers ledgers
chmod u-w ledgers
```

A store restored from a backup older than the last one does not verify against the last one until the newer backups are moved aside.

## Secrets

Every append is scanned first. It is refused, naming the field and never the value, when a field name or a value looks like a password, key, token, private key, password in a URL or account id. The scan knows shapes, not secrets: a secret of an unknown shape passes. It also refuses some harmless text, for example any number of exactly seven digits standing alone.

## What is refused, and what one account cannot refuse

The plan asks that a write by anything but the program is refused. Under one account this holds only against accidents. Ledger and head files are read-only (`0400`) and their folders are not writable (`0500`) between appends, so a plain redirect, an editor, `rm` or `mv` fails.

A process running as the same user can still:

- change the modes with `chmod` and write. `verify` then detects it, unless the next points apply;
- rewrite entries newer than the last backup together with the head record, with correct hashes. `verify` does not detect this;
- rewrite or delete the backups too. With the store rewritten to match, nothing is detected, and with both deleted, `init` starts an empty store;
- append false entries through the program itself, which checks their shape, not their truth;
- write an owner decision. The program refuses when `CLAUDECODE` is set, but a process can unset it, so this stops mistakes, not intent;
- change the program.

Real refusal needs a second account that owns the store and the backups and runs the program, or a copy of the last hashes somewhere this account cannot write. Neither is set up. This is the owner's decision.
