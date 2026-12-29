# Harness v0

Status: recorded. Open: the owner confirms which local settings belong to v0 (see Open points).

Harness v0 is today's agent harness as it stands at commit `bedcf5beb` (origin/main). Every later harness version is compared with this starting point. Stage 0 task T52 ([stage-0](stages/stage-0.md)) produced it; the design is in [outer-loop](design/outer-loop.md).

## What is recorded

The script `scripts/harness_snapshot.py` writes a manifest with two commands:

- `record --repo PATH --commit SHA --out FILE [--private-dir DIR] [--local-settings FILE]` hashes each tracked file as it is stored in the commit (not the working tree), records the CLI versions and the models named in the tracked settings, and copies the private files into the private directory with secret-looking values replaced by REDACTED.
- `verify --worktree PATH --manifest FILE` checks that the worktree's HEAD is the recorded commit, that each tracked file matches its hash, and that each stored private copy matches its hash. It exits 1 on any mismatch or missing file and 2 on usage or read errors.

Tracked items at v0 (sha256 of the committed bytes):

| Path | sha256 |
|---|---|
| `AGENTS.md` | `cc01221d72441075af13a204c19ce4de367ac322166f4ba27090c5646e495f8c` |
| `CLAUDE.md` | `db748c1db80a48411eea48209ad75d901182bec75c1d993bcfa428579986e3a1` |
| `.claude/settings.json` | `f3c48cc3f16d31e266a3d4f2f2c9e91431f1d19981f8eb288cf9baab3dc1b6ac` |
| `.claude/context-diet.json` | `709d078fccbbf2ea73efdf8a7f8e1c3fd4877ea960b81fe216fa9edf846080ce` |
| `scripts/gates.toml` | `3606c5cd7c9ca0aa502c260e65e56a39cf228edb117f6e627769a5a9ef7b33ec` |
| `.claude/hooks/bash_feedback.py` | `9c341d4bf0e7321008bd1655ee07bb6f34b987e88f0b3f511cb8c8886b21a2a8` |
| `.claude/hooks/comment_feedback.py` | `aa182ef23bf3a93b4c1b7f9a74312fe24ac6d177dbac933e6332ffadf5e974a4` |
| `.claude/hooks/commit_audit.py` | `7e6ab6a32fdbaadfc8b86fad688f0e7ad72b881787c044c7621146cfdef830ec` |
| `.claude/hooks/discipline_feedback.py` | `a7426a118a63232be81bb96c2bc813fdd0897cd2e0a68bfbd4a04d84768e69cf` |
| `.claude/hooks/hook_common.py` | `6f7b6226e9849e9a0f2287ae44f5eb1feeba4ff1cfa80c12f1ae7549e0f02408` |
| `.claude/hooks/red_line_guard.py` | `684d387a6851be7d993c34aaec48358a32fe37450577a06b979ce13cde7c1250` |
| `.claude/hooks/scope_guard.py` | `4f091a0dd403cb4b60f94beac53438d8cc156a2d996b81ab4511bd267c9e722f` |
| `.claude/hooks/type_feedback.py` | `1527d0a5000d85729f06065a42b033fdefdf505129c684772952193a9f3f44c5` |

Versions: Claude Code 2.1.358; codex-cli 0.180.0 (as reported by `--version` when recorded).

Models: the tracked `.claude/settings.json` at v0 names no model, so the commit alone does not fix one. The model in use is not in the repository record; see Open points.

## Private items (kinds only, no content)

The manifest and the copies live in the private directory outside the repository. Kinds recorded:

- a project local settings file (permission rules and skill overrides; no environment block). One entry, a skill override whose key contains the text "auth", was replaced by REDACTED; this is a false positive, so a restored copy differs from the original in that one value.
- the user's global instructions file (markdown). No line matched the token-shaped pattern.
- the names of the user's skills (7 names, kept in the private manifest).

Not recorded in v0:

- the project's local instructions file: not opened, since the project rule keeps it unopened unless the owner asks;
- the user-level settings file: not read in this snapshot. A read of it was refused by the auto-mode check during the work, so the owner must decide whether it belongs to v0 and whether it can be recorded.

A complete private archive of the local settings, made earlier the same day, exists outside the repository with its own hash manifest. It includes the user-level settings, hooks, skills, commands and the project's local instructions, so the items above are recorded there and restore from it rather than from the redacted copies.

## Restore from the record

1. `git worktree add --detach DIR bedcf5beb`.
2. Copy the stored private copies to the places they came from (manual; the script does not place them).
3. Run `verify` with a script version that has the snapshot command, against DIR and the private manifest.

## Verification done

- Unit tests: `uv run pytest tests/unit/test_harness_snapshot.py --no-cov` (8 passed). Covers: hashes from the commit, detached worktree passes, altered file fails, missing hook fails, moved HEAD fails, private copy redaction and store check, CLI exit codes, unknown commit rejected.
- Lint: `uv run ruff check` and `uv run ruff format --check` on the two new Python files: pass.
- Restore proof: a clean detached worktree at `bedcf5beb` in the scratchpad passed `verify` (13 tracked files, private copies match). After one tracked file was changed there, `verify` printed `FAIL mismatch: AGENTS.md` and exited 1. The worktree was then removed with `git worktree remove --force`.

## Open points

- The owner confirms which local settings belong to v0. Candidates recorded: the project local settings file and the user's global instructions file. Not decided: the user-level settings file and the project's local instructions file (both not recorded).
- The models in use are not in the record.
- The over-redaction of one skill override key means a restored private copy is not byte-identical to the original.

## Not verified

- A restore into a worktree by copying the private files and running `verify` on the full set; only the tracked-file restore was run.
- That the claude and codex versions reproduce the same behaviour; `verify` does not check versions.
- The repository's full check (`make check`) and the repo-wide coverage gate; only the new tests and ruff were run.
