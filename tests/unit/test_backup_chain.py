"""Behaviour tests for the pure backup chain planner (no ClickHouse)."""

from datetime import date, timedelta

import pytest

from hft_platform.ops.backup_chain import (
    BackupRecord,
    ChainError,
    deletable,
    plan_next,
    restore_chain,
)

D0 = date(2026, 12, 1)


def _full(name: str, day: date, status: str = "BACKUP_CREATED") -> BackupRecord:
    return BackupRecord(name=name, kind="full", base=None, day=day, status=status)


def _inc(name: str, day: date, base: str, status: str = "BACKUP_CREATED") -> BackupRecord:
    return BackupRecord(name=name, kind="incremental", base=base, day=day, status=status)


def test_plan_next_starts_with_full_when_no_history():
    assert plan_next([], D0).kind == "full"
    assert plan_next([], D0).base is None


def test_plan_next_is_incremental_on_latest_created_backup():
    recs = [_full("daily_20261201", D0), _inc("daily_20261202", D0 + timedelta(1), "daily_20261201")]
    plan = plan_next(recs, D0 + timedelta(2))
    assert plan.kind == "incremental"
    assert plan.base == "daily_20261202"


def test_plan_next_rebases_with_full_after_window_days():
    recs = [_full("daily_20261201", D0)]
    assert plan_next(recs, D0 + timedelta(29)).kind == "incremental"
    assert plan_next(recs, D0 + timedelta(30)).kind == "full"


def test_plan_next_ignores_failed_backup_as_base():
    recs = [
        _full("daily_20261201", D0),
        _inc("daily_20261202", D0 + timedelta(1), "daily_20261201", status="BACKUP_FAILED"),
    ]
    assert plan_next(recs, D0 + timedelta(2)).base == "daily_20261201"


def test_restore_chain_lists_full_first_then_increments():
    recs = [
        _full("daily_20261201", D0),
        _inc("daily_20261202", D0 + timedelta(1), "daily_20261201"),
        _inc("daily_20261203", D0 + timedelta(2), "daily_20261202"),
    ]
    assert restore_chain(recs, "daily_20261203") == ["daily_20261201", "daily_20261202", "daily_20261203"]


def test_restore_chain_raises_when_base_missing():
    recs = [_inc("daily_20261202", D0 + timedelta(1), "daily_20261201")]
    with pytest.raises(ChainError):
        restore_chain(recs, "daily_20261202")


def test_deletable_never_removes_a_base_still_needed_by_latest_chain():
    recs = [
        _full("daily_20261201", D0),
        _inc("daily_20261202", D0 + timedelta(1), "daily_20261201"),
        _inc("daily_20261203", D0 + timedelta(2), "daily_20261202"),
    ]
    assert deletable(recs) == []


def test_deletable_removes_old_chain_only_after_new_full_is_created():
    old = [_full("daily_20261201", D0), _inc("daily_20261202", D0 + timedelta(1), "daily_20261201")]
    new_full_pending = old + [_full("daily_20261231", D0 + timedelta(30), status="CREATING_BACKUP")]
    assert deletable(new_full_pending) == []
    new_full_done = old + [_full("daily_20261231", D0 + timedelta(30))]
    assert sorted(deletable(new_full_done)) == ["daily_20261201", "daily_20261202"]


def test_deletable_keeps_old_chain_when_new_chain_has_no_created_full():
    old = [_full("daily_20261201", D0)]
    new_inc_only = old + [_inc("daily_20261231", D0 + timedelta(30), "daily_20261201")]
    assert deletable(new_inc_only) == []
