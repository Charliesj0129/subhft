"""ClickHouse backup manager with daily scheduling, verification, and notification."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from structlog import get_logger

from hft_platform.infra.ch_client import get_ch_config
from hft_platform.ops.backup_chain import (
    WINDOW_DAYS,
    BackupRecord,
    ChainError,
    Plan,
    deletable,
    plan_next,
    restore_chain,
)

if TYPE_CHECKING:
    from hft_platform.notifications.dispatcher import NotificationDispatcher

logger = get_logger("ops.backup")

_TZ_TAIPEI = ZoneInfo("Asia/Taipei")
_BACKUP_NAME_RE = re.compile(r"^daily_(\d{8})$")
_IDENTIFIER_RE = re.compile(r"^[a-z_][a-z0-9_]{0,63}$")
# system.backups.name is the full destination expression: Disk('backup_local', 'daily_YYYYMMDD/')
_DISK_NAME_RE = re.compile(r"'(daily_\d{8})/'\)$")

# A backup is a full copy of the hft database. It now takes longer than any
# sane HTTP read timeout (559 s on 2026-10-20), so it runs ASYNC and is polled.
_DEFAULT_BACKUP_TIMEOUT_S = 3600.0
_DEFAULT_POLL_INTERVAL_S = 5.0
# Free space that must remain after the backup: far above the WAL's own
# disk-full breaker (HFT_WAL_DISK_MIN_MB, 500 MB) so a backup never trips it.
_DEFAULT_MIN_FREE_AFTER_BYTES = 10 * 1024**3

# Chain mode (design: docs/operations/clickhouse-incremental-backup-design.md).
# The window is the newest N daily partitions of hft.market_data; every other
# hft table is backed up in full. ClickHouse does not persist system.backups
# across restarts, so each backup's kind and base live in a manifest the
# manager writes only after ClickHouse reports BACKUP_CREATED.
_WINDOW_TABLE = "market_data"
_WINDOW_PARTITIONS = 30
_PARTITION_RE = re.compile(r"^\d{8}$")  # PARTITION BY toYYYYMMDD(...)
_MANIFEST_NAME = "chain_manifest.json"
_MANIFEST_VERSION = 1


def _disk_expr(backup_name: str) -> str:
    return f"Disk('backup_local', '{backup_name}/')"


def window_backup_sql(backup_name: str, partitions: list[str], base: str | None) -> str:
    """BACKUP statement for a window backup: hft in full except market_data, plus its window partitions.

    ``base`` None is a FULL; otherwise an INCREMENTAL on that backup.
    """
    if not _BACKUP_NAME_RE.match(backup_name):
        raise ValueError(f"Invalid backup_name: {backup_name!r}")
    if base is not None and not _BACKUP_NAME_RE.match(base):
        raise ValueError(f"Invalid base backup name: {base!r}")
    if base == backup_name:
        raise ValueError(f"Backup {backup_name!r} cannot be its own base")
    if not partitions:
        raise ValueError("Window backup needs at least one market_data partition")
    bad = [p for p in partitions if not _PARTITION_RE.match(p)]
    if bad:
        raise ValueError(f"Invalid market_data partition(s): {bad!r}")
    parts = ", ".join(f"'{p}'" for p in sorted(partitions))
    sql = (
        # The TABLE element must come before DATABASE ... EXCEPT TABLES: ClickHouse 25.12
        # parses a comma after the EXCEPT list as another excluded table and rejects the
        # reverse order with a syntax error (verified on a scratch 25.12.3 server).
        f"BACKUP TABLE hft.{_WINDOW_TABLE} PARTITIONS {parts}, "
        f"DATABASE hft EXCEPT TABLES hft.{_WINDOW_TABLE} "
        f"TO {_disk_expr(backup_name)}"
    )
    if base is not None:
        sql += f" SETTINGS base_backup = {_disk_expr(base)}"
    return sql + " ASYNC"


class BackupError(Exception):
    """Raised when backup execution or verification fails."""


def _get_ch_client(
    host: str,
    port: int,
    user: str,
    password: str,
) -> Any:
    """Return a clickhouse_connect Client (HTTP interface)."""
    from hft_platform.infra.ch_client import get_ch_client

    return get_ch_client(host=host, port=port, username=user, password=password)


class BackupManager:
    """Orchestrates daily ClickHouse backup, verification, cleanup, and notification.

    Designed for synchronous cron invocation. Async NotificationDispatcher
    calls are bridged via asyncio.run().
    """

    __slots__ = (
        "_ch_host",
        "_ch_port",
        "_ch_user",
        "_ch_password",
        "_retain_days",
        "_backup_dir",
        "_notifier",
        "_metrics",
        "_backup_timeout_s",
        "_poll_interval_s",
        "_min_free_after_bytes",
        "_chain",
        "_window_days",
        "_window_partitions",
        "_prune_legacy",
    )

    def __init__(
        self,
        retain_days: int | None = None,
        backup_dir: str = "/backups",
        notifier: NotificationDispatcher | None = None,
        ch_host: str | None = None,
        ch_port: int | None = None,
        ch_user: str | None = None,
        ch_password: str | None = None,
        backup_timeout_s: float = _DEFAULT_BACKUP_TIMEOUT_S,
        poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
        min_free_after_bytes: int = _DEFAULT_MIN_FREE_AFTER_BYTES,
        chain: bool | None = None,
        window_days: int = WINDOW_DAYS,
        window_partitions: int = _WINDOW_PARTITIONS,
        prune_legacy: bool | None = None,
    ) -> None:
        _cfg = get_ch_config()
        self._ch_host = ch_host or _cfg["host"]
        # Uses HTTP port (clickhouse-connect); env default matches platform convention
        self._ch_port = ch_port or int(os.getenv("HFT_CLICKHOUSE_PORT", "8123"))
        self._ch_user = ch_user or _cfg["username"]
        self._ch_password = ch_password if ch_password is not None else _cfg["password"]
        self._retain_days = retain_days if retain_days is not None else int(os.getenv("HFT_BACKUP_RETAIN_DAYS", "7"))
        self._backup_dir = backup_dir
        self._notifier = notifier
        self._metrics: Any = None
        self._backup_timeout_s = backup_timeout_s
        self._poll_interval_s = poll_interval_s
        self._min_free_after_bytes = min_free_after_bytes
        # Chain mode is opt-in: until the owner enables it, the legacy
        # full-database backup with age-based retention runs unchanged.
        self._chain = chain if chain is not None else os.getenv("HFT_BACKUP_CHAIN", "0") == "1"
        self._window_days = window_days
        self._window_partitions = window_partitions
        # Legacy full-database backups are kept in chain mode unless the owner opts in.
        self._prune_legacy = (
            prune_legacy if prune_legacy is not None else os.getenv("HFT_BACKUP_PRUNE_LEGACY", "0") == "1"
        )

    def _now(self) -> datetime:
        return datetime.now(tz=_TZ_TAIPEI)

    def _client(self) -> Any:
        assert self._ch_host is not None  # guaranteed by __init__
        assert self._ch_user is not None  # guaranteed by __init__
        return _get_ch_client(self._ch_host, self._ch_port, self._ch_user, self._ch_password)

    def _get_metrics(self) -> Any:
        if self._metrics is None:
            try:
                from hft_platform.observability.metrics import MetricsRegistry

                self._metrics = MetricsRegistry.get()
            except Exception:  # noqa: BLE001
                pass
        return self._metrics

    def run_daily(self) -> bool:
        """Execute full daily backup cycle. Returns True on success."""
        if os.getenv("HFT_BACKUP_ENABLED", "0") != "1":
            logger.info("Backup disabled (HFT_BACKUP_ENABLED != 1), skipping")
            return False

        now = self._now()
        backup_name = f"daily_{now.strftime('%Y%m%d')}"
        start = time.monotonic()

        try:
            self._check_disk_registered()
            self._abort_stale_backups()
            if self._chain:
                if not self._run_chain(backup_name, now.date()):
                    return True  # already backed up today: a logged no-op, nothing to report
                duration_s = time.monotonic() - start
                self._report_success(backup_name, duration_s)
                return True
            # Retention runs before the backup, not after it: when it ran after,
            # every failed or timed-out backup also skipped retention, and the
            # backups that piled up filled the disk (THESHOW, 2026-10-21).
            self._make_room()
            self._execute_backup(backup_name)
            self._verify_backup(backup_name)
            self._run_archive_hook(backup_name)
            duration_s = time.monotonic() - start
            self._report_success(backup_name, duration_s)
            return True
        except Exception as exc:  # noqa: BLE001 - any failure (a client timeout too) is reported, never propagated unseen
            duration_s = time.monotonic() - start
            self._report_failure(backup_name, exc, duration_s)
            return False

    # ── Pre-flight checks ───────────────────────────────────────

    def _check_disk_registered(self) -> None:
        """Verify backup_local disk is registered in ClickHouse."""
        client = self._client()
        rows = client.query("SELECT name FROM system.disks WHERE name = 'backup_local'").result_rows
        if not rows:
            raise BackupError(
                "backup_local disk not found in system.disks. "
                "Ensure clickhouse_backup.xml is mounted and ClickHouse was restarted."
            )

    def _abort_stale_backups(self) -> None:
        """Check for in-progress backups and wait/abort."""
        client = self._client()
        rows = client.query("SELECT id, name, status FROM system.backups WHERE status = 'CREATING_BACKUP'").result_rows
        if rows:
            logger.warning("Stale backup in progress, aborting", stale_backups=rows)
            raise BackupError(f"Found {len(rows)} in-progress backup(s): {rows}")

    # ── Chain mode ──────────────────────────────────────────────

    def _run_chain(self, backup_name: str, today: date) -> bool:
        """Plan FULL or INCREMENTAL, make room chain-aware, back up, verify, record.

        Returns False (and does nothing) when today's backup is already recorded.
        """
        records = self._load_manifest()
        if any(r.name == backup_name and r.status == "BACKUP_CREATED" for r in records):
            logger.info("Backup already created today; nothing to do", backup_name=backup_name)
            return False
        if any(r.name == backup_name for r in records):
            raise BackupError(f"Backup '{backup_name}' is in the chain manifest but not CREATED; refusing to overwrite")
        if (Path(self._backup_dir) / backup_name).exists():
            # Not ours (e.g. today's legacy backup, or debris of an earlier run). Running
            # BACKUP onto it would only write a BACKUP_FAILED row that marks it as debris.
            raise BackupError(
                f"'{backup_name}/' already exists in {self._backup_dir} but is not in the chain manifest; "
                "refusing to back up onto it. Inspect it and move or remove it by hand."
            )
        plan = plan_next(records, today, self._window_days)
        if plan.base is not None:
            missing = self._missing_chain_dirs(records, plan.base)
            if missing:
                logger.warning(
                    "Backup chain directories missing on disk; taking a new FULL instead of an incremental",
                    base=plan.base,
                    missing=missing,
                )
                plan = Plan(kind="full", base=None)
        partitions = self._window_partition_list()
        logger.info("Backup plan", backup_name=backup_name, kind=plan.kind, base=plan.base, partitions=len(partitions))
        self._make_room(partitions)
        self._execute_backup(backup_name, plan=plan, partitions=partitions)
        self._verify_backup(backup_name)
        # Re-read: _make_room rewrote the manifest after deleting old chains.
        records = self._load_manifest()
        records.append(BackupRecord(backup_name, plan.kind, plan.base, today, "BACKUP_CREATED", tuple(partitions)))
        self._save_manifest(records)
        return True

    def _missing_chain_dirs(self, records: list[BackupRecord], newest: str) -> list[str]:
        """Names in the restore chain of ``newest`` whose directory is not on disk.

        A broken manifest chain (ChainError) is left to _cleanup_chains, which fails closed.
        """
        try:
            chain = restore_chain(records, newest)
        except ChainError:
            return []
        root = Path(self._backup_dir)
        return [name for name in chain if not (root / name).is_dir()]

    def _manifest_path(self) -> Path:
        return Path(self._backup_dir) / _MANIFEST_NAME

    def _load_manifest(self) -> list[BackupRecord]:
        """Read the chain manifest. Missing means no chain yet; anything malformed fails closed."""
        path = self._manifest_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text())
            if data.get("version") != _MANIFEST_VERSION:
                raise ValueError(f"unsupported manifest version {data.get('version')!r}")
            records: list[BackupRecord] = []
            for item in data["backups"]:
                name, kind, base = item["name"], item["kind"], item["base"]
                if not _BACKUP_NAME_RE.match(name) or kind not in ("full", "incremental"):
                    raise ValueError(f"bad record {item!r}")
                if (kind == "full") != (base is None) or (base is not None and not _BACKUP_NAME_RE.match(base)):
                    raise ValueError(f"bad base in record {item!r}")
                partitions = tuple(str(p) for p in item.get("partitions", []))
                if any(not _PARTITION_RE.match(p) for p in partitions):
                    raise ValueError(f"bad partitions in record {item!r}")
                day = date.fromisoformat(item["day"])
                records.append(BackupRecord(name, kind, base, day, str(item["status"]), partitions))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise BackupError(f"Backup chain manifest {path} is unreadable: {exc}") from exc
        return records

    def _save_manifest(self, records: list[BackupRecord]) -> None:
        """Write the manifest atomically (temp file + rename in the same directory)."""
        path = self._manifest_path()
        payload = {
            "version": _MANIFEST_VERSION,
            "backups": [
                {
                    "name": r.name,
                    "kind": r.kind,
                    "base": r.base,
                    "day": r.day.isoformat(),
                    "status": r.status,
                    "partitions": list(r.partitions),
                }
                for r in sorted(records, key=lambda r: (r.day, r.name))
            ],
        }
        tmp = path.with_suffix(".json.tmp")
        # Durable across a crash: the data reaches disk before the rename, and the
        # rename itself reaches disk before this returns.
        with tmp.open("w") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _window_partition_list(self) -> list[str]:
        """The newest window_partitions active partitions of hft.market_data, oldest first."""
        rows = (
            self._client()
            .query(
                "SELECT DISTINCT partition FROM system.parts "
                "WHERE active AND database = 'hft' AND table = {table:String} "
                "ORDER BY partition DESC LIMIT {limit:UInt32}",
                parameters={"table": _WINDOW_TABLE, "limit": int(self._window_partitions)},
            )
            .result_rows
        )
        partitions = sorted(str(row[0]) for row in rows)
        if not partitions:
            # Never fall back to the whole table: that is the 37 GiB copy this mode exists to avoid.
            raise BackupError("No active hft.market_data partitions found; refusing a window backup")
        bad = [p for p in partitions if not _PARTITION_RE.match(p)]
        if bad:
            raise BackupError(f"Unexpected hft.market_data partition value(s) {bad!r}; refusing a window backup")
        return partitions

    def _cleanup_chains(self) -> frozenset[str]:
        """Delete what backup_chain.deletable allows, plus legacy dirs once a window chain exists.

        Returns the names the manifest records as BACKUP_CREATED after cleanup
        (debris removal must never touch them).
        """
        records = self._load_manifest()
        try:
            doomed = set(deletable(records))
        except ChainError as exc:
            raise BackupError(f"Backup chain manifest is not restorable, deleting nothing: {exc}") from exc
        created_records = sorted((r for r in records if r.status == "BACKUP_CREATED"), key=lambda r: r.day)
        created = {r.name for r in created_records}
        if created_records:
            missing = self._missing_chain_dirs(records, created_records[-1].name)
            if missing:
                # The newest chain is not restorable from disk: the older chains may be
                # the only good copies. Delete nothing until a later run's newest chain
                # is complete on disk; the caller takes a replacement FULL meanwhile.
                logger.warning(
                    "Newest backup chain incomplete on disk; skipping all deletions this run",
                    newest=created_records[-1].name,
                    missing=missing,
                )
                return frozenset(created)
        kept = created - doomed

        backup_root = Path(self._backup_dir)
        # Legacy full-database backups (not in the manifest) go only once a window
        # chain with a CREATED FULL is the newest chain: deletable() returning a
        # non-empty kept chain is that proof, because it raised or kept nothing otherwise.
        legacy: list[str] = []
        if kept and self._prune_legacy and backup_root.exists():
            known = {r.name for r in records}
            legacy = sorted(
                e.name
                for e in backup_root.iterdir()
                if e.is_dir() and _BACKUP_NAME_RE.match(e.name) and e.name not in known
            )

        for name in sorted(doomed) + legacy:
            if name in kept:  # belt and braces: a name the newest chain needs is never removed
                raise BackupError(f"Refusing to delete '{name}': the newest chain still needs it")
            path = backup_root / name
            if path.is_dir():
                logger.info("Removing backup no chain needs", name=name, legacy=name in legacy)
                shutil.rmtree(path)
        if doomed:
            self._save_manifest([r for r in records if r.name not in doomed])
        return frozenset(kept)

    # ── Core operations ─────────────────────────────────────────

    def _execute_backup(self, backup_name: str, plan: Plan | None = None, partitions: list[str] | None = None) -> None:
        """Run the BACKUP ASYNC and poll it to a terminal status.

        Without a plan this is the legacy BACKUP DATABASE hft; with one it is a
        window FULL or INCREMENTAL (see window_backup_sql).
        """
        if not _BACKUP_NAME_RE.match(backup_name):
            raise ValueError(f"Invalid backup_name: {backup_name!r}")
        if plan is None:
            sql = f"BACKUP DATABASE hft TO Disk('backup_local', '{backup_name}/') ASYNC"
        else:
            sql = window_backup_sql(backup_name, partitions or [], plan.base)
        client = self._client()
        logger.info("Executing backup", backup_name=backup_name, sql=sql)
        client.command(sql)
        # ASYNC returns at once; the backup's own row in system.backups is the
        # progress signal. _abort_stale_backups guaranteed no other backup was
        # running, so the newest row for this name is the one just started.
        disk_name = f"Disk('backup_local', '{backup_name}/')"
        deadline = time.monotonic() + self._backup_timeout_s
        while True:
            rows = client.query(
                "SELECT status, error FROM system.backups WHERE name = {name:String} ORDER BY start_time DESC LIMIT 1",
                parameters={"name": disk_name},
            ).result_rows
            status = rows[0][0] if rows else "UNKNOWN"
            if status != "CREATING_BACKUP":
                return
            if time.monotonic() >= deadline:
                raise BackupError(
                    f"Backup '{backup_name}' still CREATING_BACKUP after {self._backup_timeout_s:.0f}s; "
                    "the next run's stale-backup check will refuse to start until it ends"
                )
            time.sleep(self._poll_interval_s)

    def _backup_history(self) -> dict[str, set[str]]:
        """Return {backup dir name: every status system.backups recorded for it}."""
        rows = self._client().query("SELECT name, status FROM system.backups").result_rows
        history: dict[str, set[str]] = {}
        for disk_name, status in rows:
            match = _DISK_NAME_RE.search(str(disk_name))
            if match:
                history.setdefault(match.group(1), set()).add(str(status))
        return history

    def _make_room(self, window: list[str] | None = None) -> None:
        """Prune, drop failed debris, then refuse to start without room.

        Legacy mode (window None) prunes by age and never prunes the newest
        backup ClickHouse reports as BACKUP_CREATED, so a run of failures cannot
        age the last good backup away. Chain mode prunes whole chains only
        (see _cleanup_chains) and sizes the check to the window.
        """
        history = self._backup_history()
        protected: frozenset[str] = frozenset()
        if window is None:
            complete = sorted(name for name, statuses in history.items() if "BACKUP_CREATED" in statuses)
            self._cleanup_old_backups(keep=frozenset(complete[-1:]))
        else:
            # system.backups is in memory and empties on a ClickHouse restart;
            # the manifest is what says a directory holds a good backup.
            protected = self._cleanup_chains()

        backup_root = Path(self._backup_dir)
        for name, statuses in sorted(history.items()):
            # A name that ever reached BACKUP_CREATED holds a good backup even if
            # a later rerun under the same name failed (BACKUP_ALREADY_EXISTS).
            if "BACKUP_FAILED" in statuses and "BACKUP_CREATED" not in statuses and name not in protected:
                debris = backup_root / name
                if (debris / ".backup").exists():
                    # ClickHouse writes .backup last, so this directory holds a finished
                    # backup; the FAILED row is from a later rerun under the same name.
                    logger.warning("Keeping completed backup despite FAILED-only history", name=name)
                    continue
                if debris.is_dir():
                    logger.warning("Removing failed backup debris", name=name)
                    shutil.rmtree(debris)

        if window is None:
            rows = (
                self._client()
                .query("SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND database = 'hft'")
                .result_rows
            )
        else:
            # Upper bound for both kinds: an incremental stores at most the window itself.
            rows = (
                self._client()
                .query(
                    "SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND database = 'hft' "
                    "AND (table != {table:String} OR partition IN {partitions:Array(String)})",
                    parameters={"table": _WINDOW_TABLE, "partitions": list(window)},
                )
                .result_rows
            )
        needed = int(rows[0][0] or 0) + self._min_free_after_bytes if rows else self._min_free_after_bytes
        free = shutil.disk_usage(self._backup_dir).free
        if free < needed:
            scope = "database" if window is None else "window"
            raise BackupError(
                f"Not enough free space for a backup: need {needed / 1024**3:.1f} GiB "
                f"({scope} + {self._min_free_after_bytes / 1024**3:.0f} GiB reserve), "
                f"free {free / 1024**3:.1f} GiB"
            )

    def _verify_backup(self, backup_name: str) -> None:
        """Verify backup completed successfully."""
        client = self._client()
        # system.backups.name is the full Disk(...) expression, not just the backup name
        disk_name = f"Disk('backup_local', '{backup_name}/')"
        rows = client.query(
            "SELECT status, error FROM system.backups WHERE name = {name:String} ORDER BY start_time DESC LIMIT 1",
            parameters={"name": disk_name},
        ).result_rows
        if not rows:
            raise BackupError(f"No backup entry found in system.backups for '{backup_name}'")
        status, error = rows[0]
        if status != "BACKUP_CREATED":
            # The first line names the ClickHouse error; the rest is a server stack trace.
            raise BackupError(f"Backup '{backup_name}' status is '{status}': {str(error).split(chr(10), 1)[0]}")

        # system.backups status is the authoritative success signal from
        # ClickHouse itself. The filesystem size check below is best-effort
        # observability only — the ClickHouse container (backup writer) and
        # this process (hft-engine container) can run as different UIDs, so
        # a partially-unreadable directory tree silently under-counts to 0
        # (pathlib's rglob skips unreadable subdirs without raising) rather
        # than reflecting a real empty/failed backup. Never fail on this.
        try:
            backup_path = Path(self._backup_dir) / backup_name
            size = self._backup_size_bytes(backup_name) if backup_path.exists() else 0
            logger.info("Backup verified", backup_name=backup_name, status=status, visible_size_bytes=size)
        except OSError:
            logger.info("Backup verified via system.backups (filesystem check skipped)", backup_name=backup_name)

    def _cleanup_old_backups(self, keep: frozenset[str] = frozenset()) -> None:
        """Remove backups older than retain_days based on directory name parsing; never those in ``keep``.

        Refuses outright when a chain manifest exists: age-based deletion would remove
        bases that chain-mode incrementals still need (chain mode switched off by mistake).
        """
        backup_root = Path(self._backup_dir)
        if not backup_root.exists():
            return
        if self._manifest_path().exists():
            raise BackupError(
                f"{_MANIFEST_NAME} exists in {self._backup_dir}: chain backups are present, so legacy age-based "
                "cleanup is refused. Set HFT_BACKUP_CHAIN=1, or retire the chain by hand."
            )

        now = datetime.now(tz=_TZ_TAIPEI)
        removed = 0
        for entry in sorted(backup_root.iterdir()):
            if not entry.is_dir():
                continue
            match = _BACKUP_NAME_RE.match(entry.name)
            if not match:
                continue
            try:
                backup_date = datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=_TZ_TAIPEI)
            except ValueError:
                continue
            age_days = (now - backup_date).days
            if age_days > self._retain_days and entry.name not in keep:
                logger.info("Removing old backup", name=entry.name, age_days=age_days)
                shutil.rmtree(entry)
                removed += 1

        if removed:
            logger.info("Cleanup complete", removed=removed)

    def _run_archive_hook(self, backup_name: str) -> None:
        """Override point for cold archival. No-op by default."""

    # ── Reporting ───────────────────────────────────────────────

    def _backup_size_bytes(self, backup_name: str) -> int:
        backup_path = Path(self._backup_dir) / backup_name
        if not backup_path.exists():
            return 0
        return sum(f.stat().st_size for f in backup_path.rglob("*") if f.is_file())

    def _count_retained(self) -> int:
        backup_root = Path(self._backup_dir)
        if not backup_root.exists():
            return 0
        return sum(1 for d in backup_root.iterdir() if d.is_dir() and _BACKUP_NAME_RE.match(d.name))

    def _report_success(self, backup_name: str, duration_s: float) -> None:
        size_bytes = self._backup_size_bytes(backup_name)
        retained = self._count_retained()
        size_mb = size_bytes / (1024 * 1024)
        now_ts = time.time()

        metrics = self._get_metrics()
        if metrics:
            metrics.backup_last_success_ts.set(now_ts)
            metrics.backup_size_bytes.set(size_bytes)
            metrics.backup_duration_seconds.set(duration_s)
            metrics.backup_retained_count.set(retained)

        logger.info(
            "Backup success",
            backup_name=backup_name,
            size_mb=round(size_mb, 1),
            duration_s=round(duration_s, 1),
            retained=retained,
        )

        if self._notifier:
            import asyncio

            asyncio.run(
                self._notifier.notify_backup_success(
                    date_str=backup_name.removeprefix("daily_"),
                    size_mb=round(size_mb, 1),
                    duration_s=round(duration_s, 1),
                    retained_count=retained,
                )
            )

    def _report_failure(self, backup_name: str, error: Exception, duration_s: float) -> None:
        # Find last success date
        last_success = "unknown"
        backup_root = Path(self._backup_dir)
        if backup_root.exists():
            dates = []
            for d in backup_root.iterdir():
                m = _BACKUP_NAME_RE.match(d.name)
                if m and d.name != backup_name:
                    dates.append(m.group(1))
            if dates:
                last_success = max(dates)

        metrics = self._get_metrics()
        if metrics:
            metrics.backup_duration_seconds.set(duration_s)

        logger.warning(
            "Backup failed",
            backup_name=backup_name,
            error=str(error),
            last_success=last_success,
        )

        if self._notifier:
            import asyncio

            asyncio.run(
                self._notifier.notify_backup_failed(
                    date_str=backup_name.removeprefix("daily_"),
                    error=str(error),
                    last_success_date=last_success,
                )
            )

    # ── Restore operations ──────────────────────────────────────

    def restore(self, backup_name: str, target_db: str = "hft") -> None:
        """Restore full database from backup."""
        if not _BACKUP_NAME_RE.match(backup_name):
            raise ValueError(f"Invalid backup_name: {backup_name!r}")
        if not _IDENTIFIER_RE.match(target_db):
            raise ValueError(f"Invalid target_db: {target_db!r}")
        client = self._client()
        if target_db == "hft":
            sql = f"RESTORE DATABASE hft FROM Disk('backup_local', '{backup_name}/')"
        else:
            sql = f"RESTORE DATABASE hft AS {target_db} FROM Disk('backup_local', '{backup_name}/')"
        logger.info("Executing restore", backup_name=backup_name, target_db=target_db)
        client.command(sql)

    def restore_table(self, backup_name: str, table: str, target_db: str = "hft") -> None:
        """Restore a single table from backup."""
        if not _BACKUP_NAME_RE.match(backup_name):
            raise ValueError(f"Invalid backup_name: {backup_name!r}")
        if not _IDENTIFIER_RE.match(table):
            raise ValueError(f"Invalid table: {table!r}")
        if not _IDENTIFIER_RE.match(target_db):
            raise ValueError(f"Invalid target_db: {target_db!r}")
        client = self._client()
        if target_db == "hft":
            sql = f"RESTORE TABLE hft.{table} FROM Disk('backup_local', '{backup_name}/')"
        else:
            sql = f"RESTORE TABLE hft.{table} AS {target_db}.{table} FROM Disk('backup_local', '{backup_name}/')"
        logger.info("Executing table restore", backup_name=backup_name, table=table, target_db=target_db)
        client.command(sql)

    def verify_restore(self, backup_name: str) -> dict[str, tuple[int, int]]:
        """Restore to temp DB, compare row counts, drop temp DB.

        Returns {table_name: (original_count, restored_count)}.
        Raises BackupError if any mismatch found.
        """
        temp_db = "hft_restore_test"
        client = self._client()

        try:
            self.restore(backup_name, target_db=temp_db)

            result = client.query("SELECT name FROM system.tables WHERE database = 'hft'")
            tables = [row[0] for row in result.result_rows]

            if not _IDENTIFIER_RE.match(temp_db):
                raise ValueError(f"Invalid temp_db: {temp_db!r}")

            window = self._backup_window(backup_name)
            results: dict[str, tuple[int, int]] = {}
            mismatches: list[str] = []

            for table in tables:
                if not _IDENTIFIER_RE.match(table):
                    logger.warning("Skipping table with invalid identifier", table=table)
                    continue
                # table validated via _IDENTIFIER_RE.match above; temp_db
                # validated by ValueError guard; ClickHouse rejects unknown
                # identifiers with a hard error.
                if table == _WINDOW_TABLE and window:
                    # A window backup holds only these partitions; compare over them only.
                    where = " WHERE _partition_id IN {partitions:Array(String)}"
                    params: dict[str, Any] | None = {"partitions": list(window)}
                    orig = client.query(f"SELECT count() FROM hft.{table}{where}", parameters=params).result_rows[0][0]  # nosec B608
                    restored = client.query(
                        f"SELECT count() FROM {temp_db}.{table}{where}",  # nosec B608
                        parameters=params,
                    ).result_rows[0][0]
                else:
                    orig = client.query(f"SELECT count() FROM hft.{table}").result_rows[0][0]  # nosec B608
                    restored = client.query(f"SELECT count() FROM {temp_db}.{table}").result_rows[0][0]  # nosec B608
                results[table] = (orig, restored)
                if orig != restored:
                    mismatches.append(f"{table}: orig={orig} restored={restored}")

            if mismatches:
                raise BackupError(f"Row count mismatches: {'; '.join(mismatches)}")

            return results
        finally:
            try:
                client.command(f"DROP DATABASE IF EXISTS {temp_db}")
            except Exception:  # noqa: BLE001
                logger.warning("Failed to drop temp DB", temp_db=temp_db)

    def _backup_window(self, backup_name: str) -> tuple[str, ...]:
        """market_data partitions a chain-mode backup holds; empty for a legacy full-database backup."""
        if not self._manifest_path().exists():
            return ()
        for record in self._load_manifest():
            if record.name == backup_name:
                return record.partitions
        return ()

    def list_backups(self) -> list[dict[str, Any]]:
        """List available backups with name, date, size."""
        backup_root = Path(self._backup_dir)
        if not backup_root.exists():
            return []

        backups: list[dict[str, Any]] = []
        for entry in sorted(backup_root.iterdir()):
            if not entry.is_dir():
                continue
            match = _BACKUP_NAME_RE.match(entry.name)
            if not match:
                continue
            size = sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
            backups.append(
                {
                    "name": entry.name,
                    "date": match.group(1),
                    "size_bytes": size,
                    "size_mb": round(size / (1024 * 1024), 1),
                }
            )
        return backups
