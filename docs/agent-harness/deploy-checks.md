# Checks for deploys, environment variables and migrations

Three offline checks. None opens `.env`, a settings module or a container, and none
prints a value.

| Check | Command | Runs in CI | Fails when |
| --- | --- | --- | --- |
| Environment contract | `make env-contract-check` | yes, in `harness-check` | a required variable is not provided by compose, or the code and the contract disagree |
| Migrations | `make migration-check` | yes, in `harness-check` | a rebuild, DROP or MODIFY loses a column, default, codec, key, setting, TTL, table or type, a TTL changes, a table is truncated, or a statement is not parsed |
| Config removals | `make config-removal-check BASE=<deployed commit>` | no: CI does not know what is deployed | a removal leaves a strategy without symbols, without the month its family is bound to, or out of the registry, or removes a configuration file |

## Recorded incidents

Each was rebuilt as a unit test, and on 2026-12-26 the checks were also run by hand on the files from git history.

| Incident (inventory) | Caught as | Historical input |
| --- | --- | --- |
| 2026-03-03, wal-loader lost the shared ClickHouse keys | required names not named for `wal-loader` | compose at `82ed01875^` |
| 2026-08-21, `HFT_DLQ_ARCHIVE_PATH` unset | same, for that name | compose at `352742208^` |
| 2026-08-21, `hft.fills` rebuilt from an old column list | five lost columns | migrations before `20260821` |
| 2026-08-23, seed symbol removed from a family-bound strategy | last static symbol removed | config around `c14f8501d` |

## Environment contract

`config/harness/env_contract.toml` lists, per compose service, every name read by the modules its entry point
imports. That is a superset of what is read at startup. After adding a read, run
`uv run python scripts/check_env_contract.py --update` and classify what is marked `unclassified`. The level
is a judgement by whoever writes it; the check only verifies that `required` names are provided. Names the
host's `.env` adds without an entry in compose `environment` do not count as provided. `$NAME` counts like
`${NAME}`. A later compose file that replaces `command` also drops the `NAME=value` prefix of the earlier one.
A service runs platform code if it uses the platform image, builds the repository, or starts `hft` or
`hft_platform`. The `entry` of a service must name what its `command` and `entrypoint` start; a service with
neither runs the image's command and is not compared. A read name is resolved in its own module or through
an explicit import. Reads whose name is built at run time are printed and not checked.

## Migrations

Losses already in the tree are printed as `ACCEPTED` with a reason (`ACCEPTED` in
`scripts/check_migrations.py`). A loss a later migration restores is printed as `REPAIRED`; rows lost in
between are not seen. Open findings as of this change:

- `hft.fills` has had no TTL since the 2026-04-25 rebuild. The owner decided on 2026-12-26 to keep it so.
- The 2026-04-27 rebuild cut the TTL of `audit.risk_log`, `audit.guardrail_log` and `audit.orders_log` from 730 days to 90, 365 and 180, and the file gives no reason. The migration that restores 730 days is merged (#826), and on 2026-12-27 all three production tables had 730 days.
- Read-only queries on the production server on 2026-12-26 confirmed both TTL findings. Both `20260505_001` migrations are applied there, in the same run, so nothing was skipped on that server.
- Two migrations share version `20260505_001`; a database that applied one before the other existed skips the
  second.

## Config removals

Run it with the commit that is deployed as `BASE`. It lists every removed key, also in `config/loops/<id>.yaml`,
`config/base/fees/` and the lines of `config/symbols.list` with its includes. `config/risk.yaml` and
`config/loops/*.symbols.yaml` are left out: the product reads neither. It fails when an enabled strategy is
removed (a new id of the same class counts as a rename) or loses its symbols, or when no symbol has a family
root, continuous code (`TMFR1`, in the list `TMF@front`) or symbol tag it needs. It does not check that a loop file still names an existing strategy id. Removing the static symbol of a
family-bound strategy is reported even when the removal is intended; repeat the script with
`--accept "<finding>"` once it has been read.

Known limits, each found by a second model: a static code removed only from `config/symbols.list` or its includes; a
tag written as one string, `symbols: "tag:tmf"`, that no symbol has any more; in the environment contract a
command that sets a name to `$$OTHER` counts as set; two rebuilds that reuse one helper table name give a false
finding.

## Commands for the owner

These need a host or a ClickHouse server and were not run.

Check that the host sets the `required-host` names. The first command writes names only, of non-empty
entries, on the host; copy that file to the checkout.

    sed -n 's/^\([A-Z_][A-Z0-9_]*\)=..*/\1/p' .env > host-names.txt
    make env-contract-check HOST_NAMES=host-names.txt

Compare the server's real schema with the model (column names and types only):

    docker exec clickhouse clickhouse-client -q "SELECT database, table, name, type FROM system.columns WHERE database IN ('hft','audit','research') FORMAT TSV" > columns.tsv
    make migration-check COLUMNS_TSV=columns.tsv

See which migration versions the server has recorded:

    docker exec clickhouse clickhouse-client -q "SELECT version, name FROM hft.schema_migrations ORDER BY version"
