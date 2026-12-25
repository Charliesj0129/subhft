# Contributing

## Setup

Python 3.12+, [uv](https://docs.astral.sh/uv/), and Docker Compose for ClickHouse, Redis and monitoring.

```bash
git clone https://github.com/Charliesj0129/subhft.git && cd subhft
make dev                              # install dependencies
cp .env.example .env                  # local only; gitignored, never commit it
docker compose up -d clickhouse redis
uv run hft run sim
```

More detail: [docs/guides/getting-started.md](docs/guides/getting-started.md).

## Workflow

1. Read [AGENTS.md](AGENTS.md): the red lines and the facts no check can catch. It applies to people and AI agents.
2. One branch per feature, in its own worktree, so `main` and other people's work stay untouched:

   ```bash
   git fetch origin
   git worktree add ~/hft_worktrees/<theme> -b feat/<theme> origin/main
   ```

3. Keep drafts, agent notes and experiment output out of the commit.
   [docs/outputs_and_artifacts.md](docs/outputs_and_artifacts.md) says what may be tracked and for how long;
   `tests/unit/test_repo_hygiene.py` checks it.
4. Run `make check` while working and `make pr-ready` before opening the pull request. `pr-ready` runs every
   make target CI runs and prints `SKIPPED` for what cannot run locally.
5. Open a pull request into `main`. It needs green CI. GitHub deletes the branch after the merge; remove the
   worktree with `git worktree remove`, or let `make workspace-gc` find it.

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/), for example
`fix(normalizer): handle one-sided LOB snapshots`.

## Code rules

Checked by `make lint`, `make typecheck` and `make discipline`:

- Prices are scaled integers (x10000), never `float`.
- `structlog`, not `print()`; `timebase.now_ns()`, not `datetime.now()`.
- No blocking IO on the hot path; `__slots__` on hot-path dataclasses.
- Naming: [docs/guides/naming-conventions.md](docs/guides/naming-conventions.md).

## Tests

- New code needs at least 80% line coverage; hot-path code (`normalizer`, `lob_engine`, `risk`) 90%.
- Name tests `test_<behavior>_<scenario>`. Every test has an `assert`. No fixed sleeps.
- A bug fix comes with a test that fails before the fix.

## Moving or removing files

Compose files, CI workflows, the Makefile, the Dockerfile and the production host's cron point at paths
directly. Run `git grep -F <path>` and update every reference in the same change.

The production host is deployed only by hand; read [docs/runbooks/deployment.md](docs/runbooks/deployment.md) first.

## License and security

Contributions are licensed under [Apache-2.0](LICENSE). Do not add code, papers or data whose licence does
not allow redistribution. Report security issues privately, as [SECURITY.md](SECURITY.md) describes.
