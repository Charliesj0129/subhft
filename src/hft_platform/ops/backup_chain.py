"""Pure chain planning for ClickHouse backups: window full + incremental.

No I/O here. The caller supplies backup records (from its own manifest or
system.backups) and gets back what to run next and what may be deleted.

Rules (design: docs/operations/clickhouse-incremental-backup-design.md):
- A FULL window backup starts a new chain. Every WINDOW_DAYS a new FULL is taken.
- Between fulls, each backup is an INCREMENTAL on the latest CREATED backup.
- An incremental cannot be restored without its base, so a chain is deleted
  only as a whole, and only after the newer chain's FULL is CREATED.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

WINDOW_DAYS = 30

Kind = Literal["full", "incremental"]


class ChainError(Exception):
    """Raised when the backup records do not form a restorable chain."""


@dataclass(frozen=True)
class BackupRecord:
    name: str
    kind: Kind
    base: str | None
    day: date
    status: str  # ClickHouse system.backups status, e.g. BACKUP_CREATED
    # market_data partitions a window backup holds; empty for records that predate it
    partitions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    kind: Kind
    base: str | None


def _created(records: list[BackupRecord]) -> list[BackupRecord]:
    return sorted((r for r in records if r.status == "BACKUP_CREATED"), key=lambda r: r.day)


def plan_next(records: list[BackupRecord], today: date, window_days: int = WINDOW_DAYS) -> Plan:
    """Decide the next backup: a FULL when there is none or the last FULL is window_days old."""
    created = _created(records)
    fulls = [r for r in created if r.kind == "full"]
    if not fulls or (today - fulls[-1].day).days >= window_days:
        return Plan(kind="full", base=None)
    return Plan(kind="incremental", base=created[-1].name)


def restore_chain(records: list[BackupRecord], name: str) -> list[str]:
    """Return the names needed to restore `name`, oldest (FULL) first."""
    by_name = {r.name: r for r in records}
    chain: list[str] = []
    seen: set[str] = set()
    current = by_name.get(name)
    while current is not None:
        if current.name in seen:
            raise ChainError(f"cycle in base links at {current.name}")
        seen.add(current.name)
        chain.append(current.name)
        if current.kind == "full":
            return list(reversed(chain))
        if current.base is None:
            raise ChainError(f"incremental {current.name} has no base")
        current = by_name.get(current.base)
        if current is None:
            raise ChainError(f"base of {chain[-1]} is missing")
    raise ChainError(f"backup {name} is not in the records")


def deletable(records: list[BackupRecord]) -> list[str]:
    """Names that may be deleted now.

    Keep the restore chain of the newest CREATED backup. Anything else is
    deletable, but only when that newest chain starts with a CREATED FULL,
    so the last good window is never removed before its replacement is complete.
    FAILED and in-progress records are never returned here (the caller handles debris).
    """
    created = _created(records)
    if not created:
        return []
    keep = set(restore_chain(records, created[-1].name))
    if not any(r.kind == "full" and r.name in keep for r in created):
        return []
    return [r.name for r in created if r.name not in keep]
