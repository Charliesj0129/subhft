"""Coverage tests for hft_platform.ops.backup_chain error paths."""

from __future__ import annotations

from datetime import date

import pytest

from hft_platform.ops.backup_chain import BackupRecord, ChainError, deletable, restore_chain

CREATED = "BACKUP_CREATED"


def _rec(name: str, kind: str, base: str | None, day: int, status: str = CREATED) -> BackupRecord:
    return BackupRecord(name=name, kind=kind, base=base, day=date(2026, 12, day), status=status)


def test_restore_chain_detects_a_cycle_in_base_links() -> None:
    records = [_rec("a", "incremental", "b", 2), _rec("b", "incremental", "a", 1)]

    with pytest.raises(ChainError, match="cycle in base links at a"):
        restore_chain(records, "a")


def test_restore_chain_rejects_incremental_without_a_base() -> None:
    records = [_rec("inc", "incremental", None, 2)]

    with pytest.raises(ChainError, match="incremental inc has no base"):
        restore_chain(records, "inc")


def test_restore_chain_rejects_unknown_backup_name() -> None:
    records = [_rec("full", "full", None, 1)]

    with pytest.raises(ChainError, match="backup nope is not in the records"):
        restore_chain(records, "nope")


def test_restore_chain_rejects_missing_base() -> None:
    records = [_rec("inc", "incremental", "gone", 2)]

    with pytest.raises(ChainError, match="base of inc is missing"):
        restore_chain(records, "inc")


def test_restore_chain_returns_full_first() -> None:
    records = [_rec("full", "full", None, 1), _rec("inc", "incremental", "full", 2)]

    assert restore_chain(records, "inc") == ["full", "inc"]


def test_deletable_keeps_everything_when_newest_chain_has_no_created_full() -> None:
    records = [
        _rec("old_full", "full", None, 1),
        _rec("old_inc", "incremental", "old_full", 2),
        _rec("new_full", "full", None, 5, status="BACKUP_FAILED"),
        _rec("new_inc", "incremental", "new_full", 6),
    ]

    assert deletable(records) == []


def test_deletable_returns_older_chain_when_newest_chain_starts_with_created_full() -> None:
    records = [
        _rec("old_full", "full", None, 1),
        _rec("old_inc", "incremental", "old_full", 2),
        _rec("new_full", "full", None, 5),
        _rec("new_inc", "incremental", "new_full", 6),
    ]

    assert sorted(deletable(records)) == ["old_full", "old_inc"]
