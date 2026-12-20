"""BackupManager guards, fallbacks and reporting paths that the chain and retention tests leave out."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.ops import backup as bk
from hft_platform.ops.backup import BackupError, BackupManager, window_backup_sql
from hft_platform.ops.backup_chain import BackupRecord

OLD = "daily_20261101"
NEW = "daily_20261201"


def disk(name: str) -> str:
    return f"Disk('backup_local', '{name}/')"


def manager(backup_dir: Path, **kwargs: Any) -> BackupManager:
    return BackupManager(
        retain_days=3,
        backup_dir=str(backup_dir),
        ch_host="clickhouse.test",
        ch_port=8123,
        ch_user="backup_user",
        ch_password="",
        **kwargs,
    )


def rows_client(*, backups: list[tuple[str, str]] = (), tables: list[str] = (), count: int = 5) -> MagicMock:
    """A ClickHouse client double answering the queries BackupManager issues."""
    client = MagicMock()

    def query(sql: str, parameters: dict[str, Any] | None = None) -> SimpleNamespace:
        if "FROM system.backups" in sql and "WHERE name" not in sql:
            return SimpleNamespace(result_rows=list(backups))
        if "FROM system.backups" in sql:
            return SimpleNamespace(result_rows=[("BACKUP_CREATED", "")])
        if "FROM system.tables" in sql:
            return SimpleNamespace(result_rows=[(t,) for t in tables])
        if "SELECT count()" in sql:
            return SimpleNamespace(result_rows=[(count,)])
        return SimpleNamespace(result_rows=[(1,)])

    client.query.side_effect = query
    return client


def record(name: str, day: date, *, kind: str = "full", base: str | None = None, status: str = "BACKUP_CREATED"):
    return BackupRecord(name, kind, base, day, status, ("20261201",))


@pytest.mark.parametrize(
    ("backup_name", "partitions", "message"),
    [
        pytest.param("../evil", ["20261201"], "Invalid backup_name", id="path-in-name"),
        pytest.param("daily_20261201; DROP", ["20261201"], "Invalid backup_name", id="sql-in-name"),
        pytest.param(NEW, [], "at least one market_data partition", id="no-partitions"),
    ],
)
def test_window_backup_sql_rejects_unsafe_or_empty_input(backup_name, partitions, message):
    with pytest.raises(ValueError, match=message):
        window_backup_sql(backup_name, partitions, None)


def test_get_ch_client_forwards_the_connection_settings_by_keyword(monkeypatch):
    monkeypatch.setattr("hft_platform.infra.ch_client.get_ch_client", lambda **kwargs: kwargs)

    assert bk._get_ch_client("ch.test", 9123, "alice", "s3cret") == {
        "host": "ch.test",
        "port": 9123,
        "username": "alice",
        "password": "s3cret",
    }


def test_client_is_built_from_the_manager_connection_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(bk, "_get_ch_client", lambda *args: args)

    assert manager(tmp_path)._client() == ("clickhouse.test", 8123, "backup_user", "")


def test_metrics_registry_is_fetched_once_and_failure_leaves_metrics_off(monkeypatch, tmp_path):
    registry = object()
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", lambda: registry)
    working = manager(tmp_path)
    assert working._get_metrics() is registry

    def broken_get() -> Any:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", broken_get)
    broken = manager(tmp_path)

    assert broken._get_metrics() is None


def test_chain_run_refuses_a_name_the_manifest_holds_without_a_created_backup(tmp_path):
    mgr = manager(tmp_path)
    mgr._save_manifest([record(NEW, date(2026, 12, 1), status="BACKUP_FAILED")])

    with pytest.raises(BackupError, match="in the chain manifest but not CREATED"):
        mgr._run_chain(NEW, date(2026, 12, 1))


def test_missing_chain_dirs_is_empty_when_the_chain_itself_is_broken(tmp_path):
    mgr = manager(tmp_path)
    orphan = record("daily_20261202", date(2026, 12, 2), kind="incremental", base=NEW)

    assert mgr._missing_chain_dirs([orphan], "daily_20261202") == []


def test_missing_chain_dirs_names_every_directory_the_chain_needs_but_disk_lacks(tmp_path):
    mgr = manager(tmp_path)
    (tmp_path / NEW).mkdir()
    base = record(NEW, date(2026, 12, 1))
    child = record("daily_20261202", date(2026, 12, 2), kind="incremental", base=NEW)

    assert mgr._missing_chain_dirs([base, child], "daily_20261202") == ["daily_20261202"]


def test_manifest_with_an_invalid_partition_is_unreadable(tmp_path):
    payload = {
        "version": 1,
        "backups": [
            {
                "name": NEW,
                "kind": "full",
                "base": None,
                "day": "2026-12-01",
                "status": "BACKUP_CREATED",
                "partitions": ["not-a-day"],
            }
        ],
    }
    (tmp_path / "chain_manifest.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(BackupError, match="unreadable.*bad partitions"):
        manager(tmp_path)._load_manifest()


def test_chain_cleanup_drops_a_doomed_record_whose_directory_is_already_gone(monkeypatch, tmp_path):
    mgr = manager(tmp_path)
    (tmp_path / NEW).mkdir()
    mgr._save_manifest([record(OLD, date(2026, 11, 1)), record(NEW, date(2026, 12, 1))])
    monkeypatch.setattr(bk, "deletable", lambda records: {OLD})

    kept = mgr._cleanup_chains()

    assert kept == frozenset({NEW})
    assert [r.name for r in mgr._load_manifest()] == [NEW]
    assert (tmp_path / NEW).is_dir()


def test_execute_backup_rejects_an_unsafe_name_before_touching_clickhouse(monkeypatch, tmp_path):
    mgr = manager(tmp_path)
    monkeypatch.setattr(BackupManager, "_client", lambda self: pytest.fail("a bad name must not reach ClickHouse"))

    with pytest.raises(ValueError, match="Invalid backup_name"):
        mgr._execute_backup("daily_1; DROP DATABASE hft")


def test_backup_history_keeps_only_rows_for_daily_backup_directories(monkeypatch, tmp_path):
    client = rows_client(
        backups=[
            (disk("daily_20261201"), "BACKUP_CREATED"),
            (disk("daily_20261201"), "BACKUP_FAILED"),
            ("Disk('backup_local', 'adhoc_copy/')", "BACKUP_CREATED"),
            ("Disk('elsewhere', 'daily_2026/')", "BACKUP_CREATED"),
        ]
    )
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)

    assert manager(tmp_path)._backup_history() == {"daily_20261201": {"BACKUP_CREATED", "BACKUP_FAILED"}}


def test_make_room_ignores_failed_history_whose_directory_does_not_exist(monkeypatch, tmp_path):
    client = rows_client(backups=[(disk("daily_20261130"), "BACKUP_FAILED")])
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)

    manager(tmp_path, min_free_after_bytes=0)._make_room()

    assert list(tmp_path.iterdir()) == []


def test_a_failing_size_check_never_fails_a_verified_backup(monkeypatch, tmp_path):
    (tmp_path / NEW).mkdir()
    monkeypatch.setattr(BackupManager, "_client", lambda self: rows_client())

    def unreadable(self: BackupManager, backup_name: str) -> int:
        raise PermissionError("other uid")

    monkeypatch.setattr(BackupManager, "_backup_size_bytes", unreadable)

    with capture_logs() as logs:
        manager(tmp_path)._verify_backup(NEW)

    assert [e["event"] for e in logs] == ["Backup verified via system.backups (filesystem check skipped)"]


def test_legacy_cleanup_removes_only_dated_backup_directories_older_than_retention(tmp_path):
    (tmp_path / "daily_20200101").mkdir()
    (tmp_path / "daily_20200102").write_bytes(b"a file named like a backup")
    (tmp_path / "notes").mkdir()
    (tmp_path / "daily_20201399").mkdir()
    (tmp_path / "daily_29991231").mkdir()

    manager(tmp_path)._cleanup_old_backups()

    assert sorted(p.name for p in tmp_path.iterdir()) == ["daily_20200102", "daily_20201399", "daily_29991231", "notes"]


def test_report_success_without_metrics_still_logs_the_outcome(monkeypatch, tmp_path):
    (tmp_path / NEW).mkdir()
    (tmp_path / NEW / "data.bin").write_bytes(b"x" * 2048)
    monkeypatch.setattr(BackupManager, "_get_metrics", lambda self: None)

    with capture_logs() as logs:
        manager(tmp_path)._report_success(NEW, 12.34)

    success = [e for e in logs if e["event"] == "Backup success"]
    assert [(e["backup_name"], e["duration_s"], e["retained"]) for e in success] == [(NEW, 12.3, 1)]


def test_report_failure_without_a_backup_directory_reports_unknown_last_success(monkeypatch, tmp_path):
    monkeypatch.setattr(BackupManager, "_get_metrics", lambda self: None)

    with capture_logs() as logs:
        manager(tmp_path / "absent")._report_failure(NEW, RuntimeError("boom"), 3.0)

    failed = [e for e in logs if e["event"] == "Backup failed"]
    assert [(e["last_success"], e["error"]) for e in failed] == [("unknown", "boom")]


def test_report_failure_names_the_newest_other_backup_as_last_success(monkeypatch, tmp_path):
    monkeypatch.setattr(BackupManager, "_get_metrics", lambda self: None)
    for name in ("daily_20261128", "daily_20261130", NEW, "scratch"):
        (tmp_path / name).mkdir()

    with capture_logs() as logs:
        manager(tmp_path)._report_failure(NEW, RuntimeError("boom"), 3.0)

    assert [e["last_success"] for e in logs if e["event"] == "Backup failed"] == ["20261130"]


def test_verify_restore_skips_tables_with_unsafe_names_and_drops_the_temp_database(monkeypatch, tmp_path):
    client = rows_client(tables=["ticks", "Bad Table; DROP"], count=7)
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)

    with capture_logs() as logs:
        results = manager(tmp_path).verify_restore(NEW)

    assert results == {"ticks": (7, 7)}
    assert [e["table"] for e in logs if e["event"] == "Skipping table with invalid identifier"] == ["Bad Table; DROP"]
    commands = [call.args[0] for call in client.command.call_args_list]
    assert commands[-1] == "DROP DATABASE IF EXISTS hft_restore_test"


def test_a_failed_temp_database_drop_is_logged_and_does_not_mask_the_result(monkeypatch, tmp_path):
    client = rows_client(tables=["ticks"])

    def command(sql: str) -> None:
        if sql.startswith("DROP DATABASE"):
            raise RuntimeError("connection reset")

    client.command.side_effect = command
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)

    with capture_logs() as logs:
        results = manager(tmp_path).verify_restore(NEW)

    assert results == {"ticks": (5, 5)}
    assert [e["temp_db"] for e in logs if e["event"] == "Failed to drop temp DB"] == ["hft_restore_test"]
