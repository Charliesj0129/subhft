#!/usr/bin/env python3
"""Sync missing ``hft.market_data`` partitions from the production host into the local archive.

Why this exists
---------------
The local ClickHouse corpus is the **only durable copy** of research market data: its
TTL was removed on 2026-07-25 and the L2 NPZ corpus was deleted on 2026-07-20. The
production host still carries the DDL's 6-month TTL, so anything not pulled before a
partition's expiry is gone permanently.

The pull procedure was previously implemented in a scratchpad script that did not
survive its session -- ``docs/operations/local-clickhouse-market-data-corpus.md`` still
cites ``scratchpad/pull_theshow_market_data.sh``, which no longer exists anywhere. This
module restores that procedure as versioned, repeatable, hash-verified tooling.

Safety properties
-----------------
* **Read-only on production.** Every remote statement is a ``SELECT``. Nothing is
  written, altered, or dropped on the remote host.
* **Stages, verifies, then inserts.** Each partition is streamed into its own staging
  table (``hft.market_data_sync_stage_<YYYYMMDD>``) and compared with the source by
  ``count()`` and digest. ``hft.market_data`` is written only after that check passes, so
  an interrupted *stream* can never leave a partial partition in the archive. The staging
  table is dropped after success and kept (and named) on any failure.
* **The final insert is NOT atomic.** ClickHouse commits an ``INSERT ... SELECT`` block by
  block, so a timeout or client failure during it can leave the partition partial. That
  failure is raised with the staging table's name. A rerun with ``--repair-partial`` (after
  confirming the server finished the INSERT and dropping the kept staging table) converges:
  it adds only the keys still missing and never re-inserts or deletes existing rows.
* **Staged keys must be unique before a repair.** When the partition already holds local
  rows, the staged ``(symbol, exch_ts, ingest_ts, seq_no)`` keys must be unique
  (``count()`` = ``uniqExact``); otherwise the anti-join could not tell a missing duplicate
  from a present one (``seq_no`` can be 0 from the recorder) and the insert is refused.
* **Never deletes or overwrites local rows.** ``market_data`` is a plain ``MergeTree``:
  re-inserting duplicates rather than replaces. The insert is a ``LEFT ANTI JOIN`` on
  ``(symbol, exch_ts, ingest_ts, seq_no)``, so only keys missing locally are added.
* **Partial local partitions are errors.** A partition whose local count or digest differs
  from the source is reported with the exact remediation. It is only filled (missing keys
  only) with an explicit ``--repair-partial``, and only when the local side is smaller.
  Inventory flags count differences; digest-only differences surface when the partition
  is synced or named with ``--partitions``.
* **Skips the in-flight partition** (today, UTC) unless ``--include-today``, because a
  partition still being written cannot be hash-verified.
* **Verifies before and after** with ``count()`` plus a ``cityHash64`` row digest on
  both sides. A partition that already matches is skipped. A mismatch aborts and prints
  the exact remediation rather than silently dropping data.
* **Dry-run is the default.** Writing requires an explicit ``--sync`` flag.

Credentials are read from the environment or ``.env`` and never appear in argv or output.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

TABLE = "hft.market_data"
DATABASE, TABLE_NAME = TABLE.split(".", 1)

# Matches the table's own PARTITION BY expression, so a partition is selected by the
# same rule that defined it. Deliberately not an ingest_ts range: that would reintroduce
# the boundary ambiguity the partition key already resolves.
PARTITION_EXPR = "toYYYYMMDD(toDateTime(ingest_ts / 1000000000))"

# The documented digest for this table. Covers identity, both timestamps, and the
# payload fields that a partial transfer would truncate.
ROW_DIGEST_EXPR = "sum(cityHash64(symbol, exch_ts, ingest_ts, price_scaled, volume, seq_no))"

REMOTE_ENV_VAR = "HFT_ARCHIVE_REMOTE"
SSH_OPTS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=15")
COPY_CHUNK_BYTES = 1 << 20

# A missing partition whose remote TTL fires within this horizon is not merely "behind" --
# it is actively about to become unrecoverable.
URGENT_HORIZON_DAYS = 30


# Staging tables live next to the target so CREATE ... AS copies its column types exactly.
STAGE_PREFIX = "market_data_sync_stage_"
# Row identity used by the missing-key insert. Payload columns are deliberately not part of
# the key: a key present locally with a different payload is surfaced by the digest check.
JOIN_KEY = ("symbol", "exch_ts", "ingest_ts", "seq_no")


class SyncError(RuntimeError):
    """Raised when an invariant that protects the archive is violated."""

    def __init__(self, message: str, *, staging_table: str | None = None, remediation: str | None = None) -> None:
        super().__init__(message)
        self.staging_table = staging_table
        self.remediation = remediation


class PartialPartitionError(SyncError):
    """A partition holds some local rows but does not match the source (count or digest)."""


class StagingVerificationError(SyncError):
    """The staged copy did not reach or did not match the source; nothing was inserted."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _env_or_dotenv(key: str, *, env_path: Path = Path(".env")) -> str:
    """Read a setting from the environment, falling back to ``.env``.

    Mirrors ``research.data_pipeline._dotenv_value``; duplicated deliberately so this
    ops script stays importable without pulling in numpy and the platform package.
    """
    value = os.environ.get(key)
    if value:
        return str(value)
    if not env_path.exists():
        return ""
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, raw = stripped.split("=", 1)
        if name.strip() == key:
            return raw.strip().strip('"').strip("'")
    return ""


@dataclass(frozen=True, slots=True)
class PartitionInfo:
    partition: str
    rows: int
    ttl_expiry: str | None = None

    @property
    def days_until_expiry(self) -> int | None:
        if not self.ttl_expiry or self.ttl_expiry.startswith("1970-01-01"):
            return None
        try:
            expiry = datetime.fromisoformat(self.ttl_expiry).replace(tzinfo=UTC)
        except ValueError:
            return None
        return (expiry - datetime.now(UTC)).days


@dataclass(slots=True)
class Inventory:
    local: dict[str, PartitionInfo] = field(default_factory=dict)
    remote: dict[str, PartitionInfo] = field(default_factory=dict)

    @property
    def missing_local(self) -> list[PartitionInfo]:
        return [info for name, info in sorted(self.remote.items()) if name not in self.local]

    @property
    def row_deltas(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name, remote_info in sorted(self.remote.items()):
            local_info = self.local.get(name)
            if local_info is not None and local_info.rows != remote_info.rows:
                out.append(
                    {
                        "partition": name,
                        "local_rows": local_info.rows,
                        "remote_rows": remote_info.rows,
                        "delta": remote_info.rows - local_info.rows,
                    }
                )
        return out

    @property
    def local_only(self) -> list[str]:
        return sorted(name for name in self.local if name not in self.remote)


# ---------------------------------------------------------------------------
# ClickHouse transports
# ---------------------------------------------------------------------------


class QueryClient(Protocol):
    def query(self, sql: str, *, timeout: int = 180) -> str: ...


# (remote SELECT ... FORMAT Native, local INSERT ... FORMAT Native) -> None; raises SyncError on failure.
StreamFn = Callable[[str, str], None]


def _local_argv(container: str) -> list[str]:
    return ["docker", "exec", "-i", container, "clickhouse-client"]


def _remote_argv(remote: str, container: str) -> list[str]:
    # -C compresses the Native stream in transit. The remote command string is a fixed
    # literal and the SQL travels on stdin, so no query text is ever shell-quoted.
    return ["ssh", "-C", *SSH_OPTS, remote, f"docker exec -i {container} clickhouse-client"]


def _run_query(argv: Sequence[str], sql: str, *, timeout: int = 180) -> str:
    proc = subprocess.run(  # noqa: S603 - argv is built from validated config, never shell
        list(argv),
        input=sql.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace").strip()
        raise SyncError(f"query failed (exit {proc.returncode}): {stderr[:500]}")
    return proc.stdout.decode("utf-8", "replace")


@dataclass(frozen=True, slots=True)
class CliClient:
    """clickhouse-client over argv. ``read_only`` enforces SELECT-only before anything runs."""

    argv: tuple[str, ...]
    read_only: bool = False

    def query(self, sql: str, *, timeout: int = 180) -> str:
        if self.read_only:
            _assert_read_only(sql)
        return _run_query(self.argv, sql, timeout=timeout)


def _native_stream(remote_argv: Sequence[str], local_argv: Sequence[str]) -> StreamFn:
    """Pipe a remote ``SELECT ... FORMAT Native`` straight into a local INSERT."""

    def stream(select_sql: str, insert_sql: str) -> None:
        _assert_read_only(select_sql)
        remote = subprocess.Popen(  # noqa: S603 - fixed argv, SQL passed on stdin
            list(remote_argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        local = subprocess.Popen(  # noqa: S603 - fixed argv plus a query built from system.columns
            [*local_argv, "--query", insert_sql],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert remote.stdin is not None and remote.stdout is not None  # noqa: S101 - PIPE guaranteed
        assert local.stdin is not None  # noqa: S101 - PIPE guaranteed

        remote.stdin.write(select_sql.encode("utf-8"))
        remote.stdin.close()
        try:
            shutil.copyfileobj(remote.stdout, local.stdin, COPY_CHUNK_BYTES)
        finally:
            local.stdin.close()

        remote_err = remote.stderr.read().decode("utf-8", "replace") if remote.stderr else ""
        local_err = local.stderr.read().decode("utf-8", "replace") if local.stderr else ""
        remote.wait(timeout=1800)
        local.wait(timeout=1800)
        # A remote failure mid-stream looks like a clean EOF to the local INSERT, which then
        # commits a partial block set and exits 0. That only ever lands in the staging table,
        # and the staging digest check catches it even when both exit codes are 0.
        if remote.returncode != 0:
            raise SyncError(f"remote SELECT failed (exit {remote.returncode}): {remote_err[:500]}")
        if local.returncode != 0:
            raise SyncError(f"local INSERT failed (exit {local.returncode}): {local_err[:500]}")

    return stream


def _fetch_partitions(client: QueryClient, *, with_ttl: bool) -> dict[str, PartitionInfo]:
    """Inventory partitions from ``system.parts`` -- metadata only, zero data scanned."""
    ttl_select = ", max(delete_ttl_info_max) AS ttl" if with_ttl else ""
    sql = (
        f"SELECT partition, sum(rows) AS rows{ttl_select} "
        f"FROM system.parts WHERE database = '{DATABASE}' AND table = '{TABLE_NAME}' AND active "
        "GROUP BY partition ORDER BY partition FORMAT TSV"
    )
    out: dict[str, PartitionInfo] = {}
    for line in client.query(sql).splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        out[parts[0]] = PartitionInfo(
            partition=parts[0],
            rows=int(parts[1]),
            ttl_expiry=parts[2] if with_ttl and len(parts) > 2 else None,
        )
    return out


def _fetch_columns(client: QueryClient) -> list[str]:
    sql = (
        f"SELECT name FROM system.columns WHERE database = '{DATABASE}' AND table = '{TABLE_NAME}' "
        "ORDER BY position FORMAT TSV"
    )
    return [line.strip() for line in client.query(sql).splitlines() if line.strip()]


def _parse_digest(line: str) -> tuple[int, str]:
    line = line.strip()
    if not line:
        return 0, "0"
    rows, digest = line.split("\t")
    return int(rows), digest


def _partition_digest(client: QueryClient, partition: str) -> tuple[int, str]:
    sql = (
        f"SELECT count() AS rows, toString({ROW_DIGEST_EXPR}) AS digest "
        f"FROM {TABLE} WHERE {PARTITION_EXPR} = {_partition_number(partition)} FORMAT TSV"
    )
    return _parse_digest(client.query(sql, timeout=600))


def _table_digest(client: QueryClient, qualified_name: str) -> tuple[int, str]:
    """Digest of a whole table -- used on the staging table, which must hold exactly one partition."""
    sql = f"SELECT count() AS rows, toString({ROW_DIGEST_EXPR}) AS digest FROM {qualified_name} FORMAT TSV"
    return _parse_digest(client.query(sql, timeout=600))


# ---------------------------------------------------------------------------
# Transfer
# ---------------------------------------------------------------------------


def _assert_read_only(sql: str) -> None:
    """Fail closed on anything but a single SELECT bound for the production host."""
    stripped = sql.lstrip()
    if stripped[:6].upper() != "SELECT" or ";" in stripped:
        raise SyncError(f"refusing non-SELECT statement on the remote host: {stripped[:80]!r}")


def _partition_number(partition: str) -> int:
    """Validate a partition id. It is interpolated into SQL and into a table name."""
    if len(partition) != 8 or not partition.isdigit():
        raise SyncError(f"invalid partition {partition!r}: expected YYYYMMDD")
    return int(partition)


def _stage_table(partition: str) -> str:
    return f"{DATABASE}.{STAGE_PREFIX}{_partition_number(partition)}"


def _table_exists(client: QueryClient, qualified_name: str) -> bool:
    return client.query(f"EXISTS TABLE {qualified_name} FORMAT TSV").strip() == "1"


def _missing_key_insert_sql(stage: str, partition: str, columns: Sequence[str]) -> str:
    """INSERT only the staged rows whose key is absent locally (anti-join, never overwrite)."""
    missing = [key for key in JOIN_KEY if key not in columns]
    if missing:
        raise SyncError(f"column list lacks anti-join key column(s) {missing}; refusing to insert")
    target = ", ".join(columns)
    staged = ", ".join(f"s.{name}" for name in columns)
    keys = ", ".join(JOIN_KEY)
    on = " AND ".join(f"s.{key} = l.{key}" for key in JOIN_KEY)
    return (
        f"INSERT INTO {TABLE} ({target}) "
        f"SELECT {staged} FROM {stage} AS s "
        f"LEFT ANTI JOIN (SELECT {keys} FROM {TABLE} WHERE {PARTITION_EXPR} = {_partition_number(partition)}) AS l "
        f"ON {on}"
    )


def _check_staged_keys_unique(local: QueryClient, stage: str, partition: str) -> None:
    """Refuse a missing-key insert whose staged keys are not unique; keep the staging table.

    With duplicate keys an anti-join cannot tell "this copy is missing" from "another copy
    with the same key is present", so it would silently under-fill the partition.
    """
    keys = ", ".join(JOIN_KEY)
    line = local.query(f"SELECT count() AS rows, uniqExact({keys}) AS keys FROM {stage} FORMAT TSV", timeout=600)
    rows, unique = (int(v) for v in line.strip().split("\t"))
    if rows == unique:
        return
    examples = local.query(
        f"SELECT {keys}, count() AS n FROM {stage} GROUP BY {keys} HAVING n > 1 ORDER BY n DESC LIMIT 5 FORMAT TSV",
        timeout=600,
    ).strip()
    raise StagingVerificationError(
        f"staged keys ({keys}) are NOT unique for {partition}: {rows:,} rows but {unique:,} distinct keys "
        f"({rows - unique:,} duplicates; seq_no may be 0 from the recorder). A missing-key insert cannot repair "
        f"this partition safely; nothing was inserted into {TABLE}. Staging table kept: {stage}. "
        f"Example duplicate keys ({keys}, count):\n{examples}",
        staging_table=stage,
        remediation=f"inspect duplicate keys in {stage}, then DROP TABLE {stage}; repair this partition manually",
    )


def _repair_command(partition: str) -> str:
    return f"uv run python scripts/sync_market_data_archive.py --partitions {partition} --sync --repair-partial"


def _check_partial(
    partition: str,
    *,
    local: tuple[int, str],
    remote: tuple[int, str],
    repair_partial: bool,
) -> None:
    """Raise for a partition that holds some local rows but does not match the source.

    A partial partition is always an error unless the operator explicitly asked for the
    missing-key repair, and even then only when the local side is strictly smaller:
    an anti-join can add rows but can never remove surplus or corrupt ones.
    """
    local_rows, local_digest = local
    remote_rows, remote_digest = remote
    summary = (
        f"partition {partition} is PARTIAL locally: local {local_rows:,} rows / digest {local_digest} vs "
        f"source {remote_rows:,} rows / digest {remote_digest}"
    )
    if local_rows >= remote_rows:
        remediation = (
            "manual inspection required -- a missing-key insert cannot repair a partition that already holds "
            f"as many or more rows than the source. List local-only keys with: SELECT {', '.join(JOIN_KEY)} "
            f"FROM {TABLE} WHERE {PARTITION_EXPR} = {_partition_number(partition)} and compare against the source"
        )
        raise PartialPartitionError(f"{summary}. {remediation}", remediation=remediation)
    if not repair_partial:
        remediation = _repair_command(partition)
        raise PartialPartitionError(
            f"{summary}. Local rows are kept as they are. To insert only the missing keys run: {remediation}",
            remediation=remediation,
        )


def transfer_partition(
    *,
    partition: str,
    columns: Sequence[str],
    remote: QueryClient,
    local: QueryClient,
    stream: StreamFn,
    repair_partial: bool = False,
) -> dict[str, Any]:
    """Copy one partition remote -> local through a verified staging table.

    1. Compare local and source count + digest; a full match is skipped.
    2. A partial local partition raises unless ``repair_partial`` (and is never "fixed" by deleting).
    3. Stream the source partition into a fresh staging table and verify it against the source.
       Nothing touches ``hft.market_data`` unless this verification passed.
    4. Insert only keys missing locally (LEFT ANTI JOIN on symbol, exch_ts, ingest_ts, seq_no).
    5. Verify the local partition against the source, then drop the staging table.
       On any failure after step 3 starts, the staging table is kept and named in the error.
    """
    partition_no = _partition_number(partition)
    remote_rows, remote_digest = _partition_digest(remote, partition)
    if remote_rows == 0:
        raise SyncError(f"partition {partition} holds no rows on the remote; nothing to transfer")

    local_rows, local_digest = _partition_digest(local, partition)
    result: dict[str, Any] = {
        "partition": partition,
        "remote_rows": remote_rows,
        "remote_digest": remote_digest,
        "local_rows_before": local_rows,
    }
    stage = _stage_table(partition)
    if (local_rows, local_digest) == (remote_rows, remote_digest):
        if _table_exists(local, stage):
            # Most likely a crash after the insert and before DROP TABLE. Never drop it here:
            # it is the operator's evidence of what the interrupted run staged.
            raise SyncError(
                f"partition {partition} already matches the source, but a leftover staging table {stage} exists "
                "(an earlier run probably stopped after its insert and before dropping it). "
                f"Nothing was written. Inspect it, then run: DROP TABLE {stage}",
                staging_table=stage,
                remediation=f"DROP TABLE {stage}",
            )
        return {**result, "status": "already_synced", "local_rows": local_rows, "local_digest": local_digest}
    if local_rows:
        _check_partial(
            partition,
            local=(local_rows, local_digest),
            remote=(remote_rows, remote_digest),
            repair_partial=repair_partial,
        )

    if _table_exists(local, stage):
        raise SyncError(
            f"staging table {stage} already exists from an earlier run; nothing was written. "
            f"Inspect it, then run: DROP TABLE {stage}  -- and re-run this script",
            staging_table=stage,
        )
    # A plain MergeTree with no TTL: the copy must not age out or merge while it is verified.
    local.query(f"CREATE TABLE {stage} AS {TABLE} ENGINE = MergeTree ORDER BY tuple()")

    column_list = ", ".join(columns)
    select_sql = f"SELECT {column_list} FROM {TABLE} WHERE {PARTITION_EXPR} = {partition_no} FORMAT Native"
    try:
        stream(select_sql, f"INSERT INTO {stage} ({column_list}) FORMAT Native")
    except (SyncError, subprocess.TimeoutExpired) as exc:
        raise StagingVerificationError(
            f"transfer into staging failed for {partition}: {exc}. Nothing was inserted into {TABLE}; "
            f"staging table kept: {stage}",
            staging_table=stage,
        ) from exc

    stage_rows, stage_digest = _table_digest(local, stage)
    if (stage_rows, stage_digest) != (remote_rows, remote_digest):
        raise StagingVerificationError(
            f"staging verification FAILED for {partition}: staged {stage_rows:,}/{stage_digest} != "
            f"source {remote_rows:,}/{remote_digest}. Nothing was inserted into {TABLE}; "
            f"staging table kept for inspection: {stage}",
            staging_table=stage,
            remediation=f"inspect {stage}, then DROP TABLE {stage}  -- and re-run this script",
        )

    if local_rows:
        _check_staged_keys_unique(local, stage, partition)

    try:
        local.query(_missing_key_insert_sql(stage, partition, columns), timeout=1800)
    except (SyncError, subprocess.TimeoutExpired) as exc:
        repair = _repair_command(partition)
        raise SyncError(
            f"missing-key INSERT into {TABLE} failed for {partition}: {exc}. The insert is not atomic, so "
            f"some blocks may have landed; no local rows were deleted. Staging table kept: {stage}. "
            "Confirm the server is no longer running the INSERT (system.processes), then run "
            f"DROP TABLE {stage}  and  {repair}  -- the rerun adds only keys still missing, so it converges.",
            staging_table=stage,
            remediation=f"DROP TABLE {stage}; {repair}",
        ) from exc

    after_rows, after_digest = _partition_digest(local, partition)
    result.update(local_rows=after_rows, local_digest=after_digest, inserted_rows=after_rows - local_rows)
    if (after_rows, after_digest) != (remote_rows, remote_digest):
        raise SyncError(
            f"post-insert verification FAILED for {partition}: local {after_rows:,}/{after_digest} != "
            f"source {remote_rows:,}/{remote_digest}. No local rows were deleted; staging table kept: {stage}. "
            f"Either a key ({', '.join(JOIN_KEY)}) is not unique -- e.g. seq_no 0 from the recorder -- so the "
            "anti-join skipped a source row whose key already existed locally, or an existing key's payload "
            "differs from the source. Inspect before any repair.",
            staging_table=stage,
        )

    local.query(f"DROP TABLE {stage}")
    return {**result, "status": "inserted", "staging_dropped": stage}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def build_inventory_payload(inventory: Inventory, *, remote_label: str) -> dict[str, Any]:
    """Reference inventory consumed by ``quality.evaluate_archive_sync``."""
    return {
        "schema": "hft_archive_inventory.v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "source": TABLE,
        "remote": remote_label,
        "partitions": [
            {
                "partition": info.partition,
                "rows": info.rows,
                "ttl_expiry": info.ttl_expiry,
            }
            for info in sorted(inventory.remote.values(), key=lambda i: i.partition)
        ],
    }


def partial_remediation(entry: dict[str, Any]) -> str:
    """Exact next step for a row-count delta from the inventory."""
    if entry["delta"] > 0:
        return _repair_command(entry["partition"]) + "  (inserts only the missing keys; never deletes)"
    return (
        "local holds MORE rows than the source -- not repairable by a missing-key insert; "
        "inspect for duplicate delivery before any manual action"
    )


def render_diff(inventory: Inventory) -> str:
    lines = [
        f"local partitions : {len(inventory.local)}  ({sum(i.rows for i in inventory.local.values()):,} rows)",
        f"remote partitions: {len(inventory.remote)}  ({sum(i.rows for i in inventory.remote.values()):,} rows)",
        "",
    ]
    missing = inventory.missing_local
    if missing:
        lines.append(f"MISSING LOCALLY ({len(missing)}):")
        for info in missing:
            days = info.days_until_expiry
            horizon = "expiry unknown" if days is None else f"{days} days until remote TTL"
            urgency = " [URGENT]" if days is not None and days <= URGENT_HORIZON_DAYS else ""
            lines.append(f"  {info.partition}  {info.rows:>12,} rows   {horizon}{urgency}")
    else:
        lines.append("MISSING LOCALLY: none")
    deltas = inventory.row_deltas
    lines.append("")
    if deltas:
        lines.append(f"ERROR: PARTIAL LOCAL PARTITIONS ({len(deltas)}) -- local row count differs from the source:")
        for entry in deltas:
            lines.append(
                f"  {entry['partition']}  local {entry['local_rows']:,} vs remote "
                f"{entry['remote_rows']:,}  (delta {entry['delta']:+,})"
            )
            lines.append(f"    remediation: {partial_remediation(entry)}")
    else:
        lines.append("PARTIAL LOCAL PARTITIONS: none -- every shared partition matches by row count")
    if inventory.local_only:
        lines += [
            "",
            f"LOCAL-ONLY ({len(inventory.local_only)}): history already aged out of the remote "
            f"({inventory.local_only[0]}..{inventory.local_only[-1]})",
        ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync_market_data_archive",
        description="Pull missing hft.market_data partitions from production into the local archive.",
    )
    parser.add_argument(
        "--remote",
        default=None,
        help=f"ssh target for the production host (default: ${REMOTE_ENV_VAR} or .env)",
    )
    parser.add_argument("--remote-container", default="clickhouse")
    parser.add_argument("--local-container", default="clickhouse")
    parser.add_argument(
        "--partitions",
        default=None,
        help="Comma-separated partitions to transfer (default: every missing partition)",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Actually transfer. Without this flag the script only reports the diff.",
    )
    parser.add_argument(
        "--include-today",
        action="store_true",
        help="Do not skip today's partition. Unsafe: it is still being written.",
    )
    parser.add_argument(
        "--repair-partial",
        action="store_true",
        help=(
            "Fill partitions that hold fewer local rows than the source by inserting only the missing keys. "
            "Never deletes or overwrites local rows."
        ),
    )
    parser.add_argument("--emit-inventory", default=None, help="Write the remote inventory JSON here")
    return parser


def _make_clients(args: argparse.Namespace, remote: str) -> tuple[QueryClient, QueryClient, StreamFn]:
    """Build (local, remote, stream). The remote client is SELECT-only by construction."""
    local_argv = _local_argv(args.local_container)
    remote_argv = _remote_argv(remote, args.remote_container)
    return (
        CliClient(tuple(local_argv)),
        CliClient(tuple(remote_argv), read_only=True),
        _native_stream(remote_argv, local_argv),
    )


def _select_partitions(args: argparse.Namespace, inventory: Inventory) -> list[str]:
    if args.partitions:
        return [p.strip() for p in args.partitions.split(",") if p.strip()]
    wanted = [info.partition for info in inventory.missing_local]
    if args.repair_partial:
        wanted += [entry["partition"] for entry in inventory.row_deltas if entry["delta"] > 0]
    return sorted(wanted)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    remote = args.remote or _env_or_dotenv(REMOTE_ENV_VAR)
    if not remote:
        print(
            f"error: no production host configured. Set {REMOTE_ENV_VAR} in the environment "
            "or .env, or pass --remote user@host.",
            file=sys.stderr,
        )
        return 2

    local_client, remote_client, stream = _make_clients(args, remote)

    try:
        inventory = Inventory(
            local=_fetch_partitions(local_client, with_ttl=False),
            remote=_fetch_partitions(remote_client, with_ttl=True),
        )
        local_columns = _fetch_columns(local_client)
        remote_columns = _fetch_columns(remote_client)
    except (SyncError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if set(local_columns) != set(remote_columns):
        only_local = sorted(set(local_columns) - set(remote_columns))
        only_remote = sorted(set(remote_columns) - set(local_columns))
        print(
            f"error: column sets diverge. local-only={only_local} remote-only={only_remote}",
            file=sys.stderr,
        )
        return 1

    print(render_diff(inventory))

    if args.emit_inventory:
        path = Path(args.emit_inventory)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = build_inventory_payload(inventory, remote_label=args.remote_container)
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"\ninventory written: {path}")

    today = datetime.now(UTC).strftime("%Y%m%d")
    wanted = _select_partitions(args, inventory)
    skipped = [p for p in wanted if p == today and not args.include_today]
    wanted = [p for p in wanted if p not in skipped]
    if skipped:
        print(f"\nskipping in-flight partition(s) {skipped} (still being written; use --include-today to force)")

    # A partial partition that this run will not repair keeps the exit code non-zero, so a
    # cron or make target cannot read "nothing to do" as "archive complete".
    unrepaired = [entry for entry in inventory.row_deltas if entry["partition"] not in wanted]
    for entry in unrepaired:
        print(
            f"error: partition {entry['partition']} is PARTIAL locally "
            f"(local {entry['local_rows']:,} vs remote {entry['remote_rows']:,}). "
            f"Remediation: {partial_remediation(entry)}",
            file=sys.stderr,
        )
    status = 1 if unrepaired else 0

    if not args.sync:
        print(f"\nDRY RUN. {len(wanted)} partition(s) would transfer: {wanted or 'none'}")
        print("Re-run with --sync to write.")
        return status
    if not wanted:
        print("\nnothing to transfer.")
        return status

    print(f"\nsyncing {len(wanted)} partition(s) via staging tables, column order from the local table...")
    results: list[dict[str, Any]] = []
    for partition in wanted:
        try:
            result = transfer_partition(
                partition=partition,
                columns=local_columns,
                remote=remote_client,
                local=local_client,
                stream=stream,
                repair_partial=args.repair_partial,
            )
        except (SyncError, subprocess.TimeoutExpired) as exc:
            failure: dict[str, Any] = {"partition": partition, "status": "failed", "error": str(exc)}
            if isinstance(exc, SyncError):
                failure["staging_table"] = exc.staging_table
                failure["remediation"] = exc.remediation
            print(f"  {partition}: FAILED -- {exc}", file=sys.stderr)
            print(json.dumps({"results": [*results, failure]}, indent=2, sort_keys=True))
            return 1
        results.append(result)
        if result["status"] == "already_synced":
            print(f"  {partition}: already matches the source ({result['local_rows']:,} rows); skipped")
        else:
            print(
                f"  {partition}: inserted {result['inserted_rows']:,} missing rows; verified "
                f"{result['local_rows']:,} rows (digest {result['local_digest']})"
            )

    print(json.dumps({"results": results}, indent=2, sort_keys=True))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
