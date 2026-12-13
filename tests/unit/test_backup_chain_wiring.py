"""BackupManager chain mode: window FULL / INCREMENTAL SQL, base choice, chain-aware deletion.

ClickHouse calls go to a fake client; nothing here talks to a server. The parse tests
run the local `clickhouse format` parser (no server) and skip when it is absent.
Design: docs/operations/clickhouse-incremental-backup-design.md.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from hft_platform.ops.backup import _TZ_TAIPEI, BackupError, BackupManager, window_backup_sql

_GIB = 1024**3
TODAY = date(2026, 12, 13)
PARTS = ["20261201", "20261202", "20261203"]


def _n(d: date) -> str:
    return f"daily_{d.strftime('%Y%m%d')}"


def _ago(days: int) -> date:
    return TODAY - timedelta(days=days)


def _disk(name: str) -> str:
    return f"Disk('backup_local', '{name}/')"


class FakeClient:
    """Answers the queries BackupManager sends; records every command."""

    def __init__(
        self,
        history: list[tuple[str, str]] | None = None,
        partitions: list[str] | None = None,
        window_bytes: int = 1 * _GIB,
        result_status: str = "BACKUP_CREATED",
    ) -> None:
        self.history = list(history or [])
        self.partitions = PARTS if partitions is None else partitions
        self.window_bytes = window_bytes
        self.result_status = result_status
        self.commands: list[str] = []
        self.queries: list[tuple[str, Any]] = []

    def command(self, sql: str) -> None:
        self.commands.append(sql)

    def query(self, sql: str, parameters: Any = None) -> MagicMock:
        self.queries.append((sql, parameters))
        rows: list[tuple[Any, ...]]
        if "FROM system.backups WHERE name" in sql:
            rows = [(self.result_status, "")]
        elif "FROM system.backups" in sql:
            rows = [(_disk(n), s) for n, s in self.history]
        elif "SELECT DISTINCT partition FROM system.parts" in sql:
            rows = [(p,) for p in sorted(self.partitions, reverse=True)]
        elif "sum(bytes_on_disk) FROM system.parts" in sql:
            rows = [(self.window_bytes,)]
        else:
            rows = []
        result = MagicMock()
        result.result_rows = rows
        return result


def _write_manifest(root: Path, records: list[tuple[str, str, str | None, date]]) -> None:
    backups = [
        {"name": n, "kind": k, "base": b, "day": d.isoformat(), "status": "BACKUP_CREATED"} for n, k, b, d in records
    ]
    (root / "chain_manifest.json").write_text(json.dumps({"version": 1, "backups": backups}))


def _manifest(root: Path) -> list[dict[str, Any]]:
    return json.loads((root / "chain_manifest.json").read_text())["backups"]


def _seed(root: Path, *names: str) -> None:
    for name in names:
        (root / name).mkdir()
        (root / name / "data.bin").write_bytes(b"x")


def _dirs(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir() if p.is_dir())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_BACKUP_ENABLED", "1")
    monkeypatch.setattr(BackupManager, "_check_disk_registered", lambda self: None)
    monkeypatch.setattr(BackupManager, "_abort_stale_backups", lambda self: None)
    monkeypatch.setattr(BackupManager, "_now", lambda self: datetime(2026, 12, 13, 6, 30, tzinfo=_TZ_TAIPEI))
    monkeypatch.setattr("hft_platform.ops.backup.shutil.disk_usage", lambda p: MagicMock(free=500 * _GIB))
    monkeypatch.setattr(BackupManager, "_report_success", lambda self, name, dur: None)


def _run(
    root: Path, client: FakeClient, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[bool, list[Exception]]:
    mgr = BackupManager(
        backup_dir=str(root),
        ch_host="localhost",
        ch_user="default",
        ch_password="",
        poll_interval_s=0.0,
        **{"chain": True, **kwargs},
    )
    failures: list[Exception] = []
    monkeypatch.setattr(BackupManager, "_report_failure", lambda self, name, err, dur: failures.append(err))
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)
    return mgr.run_daily(), failures


FULL_SQL = (
    "BACKUP TABLE hft.market_data PARTITIONS '20261201', '20261202', '20261203', "
    "DATABASE hft EXCEPT TABLES hft.market_data "
    "TO Disk('backup_local', 'daily_20261213/') ASYNC"
)


def _incr_sql(base: str) -> str:
    return FULL_SQL.removesuffix(" ASYNC") + f" SETTINGS base_backup = Disk('backup_local', '{base}/') ASYNC"


# ── SQL ─────────────────────────────────────────────────────────


def test_first_run_is_a_window_full_with_exact_sql(env, monkeypatch, tmp_path: Path) -> None:
    client = FakeClient()
    ok, failures = _run(tmp_path, client, monkeypatch)

    assert (ok, failures) == (True, [])
    assert client.commands == [FULL_SQL]
    assert _manifest(tmp_path) == [
        {
            "name": "daily_20261213",
            "kind": "full",
            "base": None,
            "day": "2026-12-13",
            "status": "BACKUP_CREATED",
            "partitions": PARTS,
        }
    ]


def test_incremental_uses_the_latest_created_backup_as_base(env, monkeypatch, tmp_path: Path) -> None:
    full, incr = _n(_ago(3)), _n(_ago(1))
    _seed(tmp_path, full, incr)
    _write_manifest(tmp_path, [(full, "full", None, _ago(3)), (incr, "incremental", full, _ago(1))])
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert (ok, failures) == (True, [])
    assert client.commands == [_incr_sql(incr)]
    assert _manifest(tmp_path)[-1] == {
        "name": "daily_20261213",
        "kind": "incremental",
        "base": incr,
        "day": "2026-12-13",
        "status": "BACKUP_CREATED",
        "partitions": PARTS,
    }


def test_full_again_once_the_last_full_is_window_days_old(env, monkeypatch, tmp_path: Path) -> None:
    full, incr = _n(_ago(30)), _n(_ago(1))
    _seed(tmp_path, full, incr)
    _write_manifest(tmp_path, [(full, "full", None, _ago(30)), (incr, "incremental", full, _ago(1))])
    client = FakeClient()

    ok, _ = _run(tmp_path, client, monkeypatch)

    assert ok is True
    assert client.commands == [FULL_SQL]
    # The new FULL is not CREATED until after this run's cleanup: the old chain stays.
    assert _dirs(tmp_path) == [full, incr]
    assert [r["name"] for r in _manifest(tmp_path)] == [full, incr, "daily_20261213"]


def test_window_is_the_newest_partitions_only(env, monkeypatch, tmp_path: Path) -> None:
    client = FakeClient(partitions=PARTS)
    _run(tmp_path, client, monkeypatch, window_partitions=3)

    # Values travel as server-side parameters, never spliced into the SQL text (bandit B608).
    part_sql, part_params = next((s, p) for s, p in client.queries if "SELECT DISTINCT partition" in s)
    assert "table = {table:String}" in part_sql
    assert part_sql.endswith("ORDER BY partition DESC LIMIT {limit:UInt32}")
    assert part_params == {"table": "market_data", "limit": 3}
    size_sql, size_params = next((s, p) for s, p in client.queries if "sum(bytes_on_disk)" in s)
    assert "table != {table:String} OR partition IN {partitions:Array(String)}" in size_sql
    assert size_params == {"table": "market_data", "partitions": PARTS}


@pytest.mark.parametrize(
    ("partitions", "match"),
    [([], "No active hft.market_data partitions"), (["20261201", "2026-12' OR 1"], "Unexpected")],
)
def test_bad_or_missing_partitions_refuse_before_any_backup(env, monkeypatch, tmp_path, partitions, match) -> None:
    client = FakeClient(partitions=partitions)
    ok, failures = _run(tmp_path, client, monkeypatch)

    assert ok is False
    assert client.commands == []
    assert isinstance(failures[0], BackupError)
    assert match in str(failures[0])


def test_window_backup_sql_rejects_self_base_and_bad_names() -> None:
    with pytest.raises(ValueError, match="own base"):
        window_backup_sql("daily_20261213", PARTS, "daily_20261213")
    with pytest.raises(ValueError, match="base backup name"):
        window_backup_sql("daily_20261213", PARTS, "x'); DROP")
    with pytest.raises(ValueError, match="partition"):
        window_backup_sql("daily_20261213", ["1'"], None)
    assert window_backup_sql("daily_20261213", list(reversed(PARTS)), None) == FULL_SQL


def test_same_day_rerun_is_a_successful_noop_after_created_backup(env, monkeypatch, tmp_path: Path) -> None:
    _seed(tmp_path, "daily_20261213")
    _write_manifest(tmp_path, [("daily_20261213", "full", None, TODAY)])
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert (ok, failures) == (True, [])
    assert client.commands == []
    assert _dirs(tmp_path) == ["daily_20261213"]
    assert [r["name"] for r in _manifest(tmp_path)] == ["daily_20261213"]


def test_failed_backup_is_not_recorded(env, monkeypatch, tmp_path: Path) -> None:
    full = _n(_ago(2))
    _seed(tmp_path, full)
    _write_manifest(tmp_path, [(full, "full", None, _ago(2))])
    client = FakeClient(result_status="BACKUP_FAILED")

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert ok is False
    assert isinstance(failures[0], BackupError)
    assert [r["name"] for r in _manifest(tmp_path)] == [full]


# ── Deletion ────────────────────────────────────────────────────


def test_old_chain_is_deleted_once_the_new_full_is_created(env, monkeypatch, tmp_path: Path) -> None:
    f1, i1, f2, i2 = _n(_ago(40)), _n(_ago(39)), _n(_ago(10)), _n(_ago(9))
    _seed(tmp_path, f1, i1, f2, i2)
    _write_manifest(
        tmp_path,
        [
            (f1, "full", None, _ago(40)),
            (i1, "incremental", f1, _ago(39)),
            (f2, "full", None, _ago(10)),
            (i2, "incremental", f2, _ago(9)),
        ],
    )
    client = FakeClient()

    ok, _ = _run(tmp_path, client, monkeypatch)

    assert ok is True
    assert _dirs(tmp_path) == [f2, i2]
    assert [r["name"] for r in _manifest(tmp_path)] == [f2, i2, "daily_20261213"]
    assert client.commands == [_incr_sql(i2)]


def test_a_base_still_needed_is_never_deleted_however_old(env, monkeypatch, tmp_path: Path) -> None:
    # 29-day-old FULL with a chain of incrementals on it: an age rule would have
    # removed the base long ago (retain_days=3) and orphaned every incremental.
    full = _n(_ago(29))
    incs = [_n(_ago(d)) for d in (20, 10, 1)]
    _seed(tmp_path, full, *incs)
    _write_manifest(
        tmp_path,
        [
            (full, "full", None, _ago(29)),
            (incs[0], "incremental", full, _ago(20)),
            (incs[1], "incremental", incs[0], _ago(10)),
            (incs[2], "incremental", incs[1], _ago(1)),
        ],
    )
    client = FakeClient()

    ok, _ = _run(tmp_path, client, monkeypatch, retain_days=3)

    assert ok is True
    assert _dirs(tmp_path) == sorted([full, *incs])
    assert [r["name"] for r in _manifest(tmp_path)] == [full, *incs, "daily_20261213"]
    assert client.commands == [_incr_sql(incs[2])]


def test_old_chain_survives_when_the_new_full_failed(env, monkeypatch, tmp_path: Path) -> None:
    f1, i1, failed_full = _n(_ago(31)), _n(_ago(2)), _n(_ago(1))
    _seed(tmp_path, f1, i1, failed_full)
    _write_manifest(tmp_path, [(f1, "full", None, _ago(31)), (i1, "incremental", f1, _ago(2))])
    client = FakeClient(history=[(failed_full, "BACKUP_FAILED")])

    ok, _ = _run(tmp_path, client, monkeypatch)

    assert ok is True
    assert client.commands == [FULL_SQL]  # retries the FULL, the old chain is still the newest
    # The fake ClickHouse writes no directory for today; debris of the failed FULL is removed.
    assert _dirs(tmp_path) == [f1, i1]
    assert [r["name"] for r in _manifest(tmp_path)] == [f1, i1, "daily_20261213"]


def test_debris_check_never_removes_a_manifest_created_backup(env, monkeypatch, tmp_path: Path) -> None:
    # After a ClickHouse restart system.backups is empty; a later failed rerun under
    # the same name leaves only BACKUP_FAILED there. The manifest still says CREATED.
    full = _n(_ago(1))
    _seed(tmp_path, full)
    _write_manifest(tmp_path, [(full, "full", None, _ago(1))])
    client = FakeClient(history=[(full, "BACKUP_FAILED")])

    ok, _ = _run(tmp_path, client, monkeypatch)

    assert ok is True
    assert full in _dirs(tmp_path)
    assert client.commands == [_incr_sql(full)]


def test_broken_chain_deletes_nothing_and_backs_up_nothing(env, monkeypatch, tmp_path: Path) -> None:
    old, incr = _n(_ago(40)), _n(_ago(1))
    _seed(tmp_path, old, incr)
    _write_manifest(
        tmp_path, [(old, "full", None, _ago(40)), (incr, "incremental", _n(_ago(5)), _ago(1))]
    )  # base daily_(5 days ago) is not in the manifest
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert ok is False
    assert "not restorable" in str(failures[0])
    assert client.commands == []
    assert _dirs(tmp_path) == [old, incr]


def test_legacy_backups_stay_until_a_window_full_exists(env, monkeypatch, tmp_path: Path) -> None:
    legacy = [_n(_ago(3)), _n(_ago(2))]
    _seed(tmp_path, *legacy)
    client = FakeClient(history=[(n, "BACKUP_CREATED") for n in legacy])

    ok, _ = _run(tmp_path, client, monkeypatch, retain_days=1)

    assert ok is True
    assert client.commands == [FULL_SQL]
    assert _dirs(tmp_path) == legacy  # FULL not yet CREATED at cleanup time; ClickHouse is fake


def test_legacy_backups_pruned_with_opt_in_once_window_full_created(env, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HFT_BACKUP_PRUNE_LEGACY", "1")
    legacy = [_n(_ago(3)), _n(_ago(2))]
    full = _n(_ago(1))
    _seed(tmp_path, *legacy, full)
    _write_manifest(tmp_path, [(full, "full", None, _ago(1))])
    (tmp_path / "manual_copy").mkdir()

    ok, _ = _run(tmp_path, FakeClient(), monkeypatch)

    assert ok is True
    assert _dirs(tmp_path) == [full, "manual_copy"]


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps({"version": 2, "backups": []}),
        json.dumps(
            {
                "version": 1,
                "backups": [
                    {
                        "name": "daily_20261201",
                        "kind": "incremental",
                        "base": None,
                        "day": "2026-12-01",
                        "status": "BACKUP_CREATED",
                    }
                ],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "backups": [
                    {"name": "../etc", "kind": "full", "base": None, "day": "2026-12-01", "status": "BACKUP_CREATED"}
                ],
            }
        ),
    ],
)
def test_malformed_manifest_fails_closed(env, monkeypatch, tmp_path: Path, content: str) -> None:
    _seed(tmp_path, _n(_ago(40)))
    (tmp_path / "chain_manifest.json").write_text(content)
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert ok is False
    assert "manifest" in str(failures[0])
    assert client.commands == []
    assert _dirs(tmp_path) == [_n(_ago(40))]


def test_free_space_check_uses_window_size(env, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("hft_platform.ops.backup.shutil.disk_usage", lambda p: MagicMock(free=20 * _GIB))
    client = FakeClient(window_bytes=15 * _GIB)

    ok, failures = _run(tmp_path, client, monkeypatch, min_free_after_bytes=10 * _GIB)

    assert ok is False
    assert client.commands == []
    assert "window + 10 GiB reserve" in str(failures[0])


def test_chain_mode_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_BACKUP_CHAIN", raising=False)
    assert BackupManager(backup_dir="/backups", ch_host="localhost")._chain is False
    monkeypatch.setenv("HFT_BACKUP_CHAIN", "1")
    assert BackupManager(backup_dir="/backups", ch_host="localhost")._chain is True


def test_legacy_path_still_backs_up_the_whole_database(env, monkeypatch, tmp_path: Path) -> None:
    client = FakeClient()
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost", chain=False, poll_interval_s=0.0)
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)
    assert mgr.run_daily() is True
    assert client.commands == ["BACKUP DATABASE hft TO Disk('backup_local', 'daily_20261213/') ASYNC"]
    assert not (tmp_path / "chain_manifest.json").exists()


# ── SQL parses on a real ClickHouse parser ────────────────────
# String-equality tests above cannot catch SQL that ClickHouse rejects: the first
# version of window_backup_sql matched its expected string and was still a syntax
# error. `clickhouse format` parses without a server; skipped when it is absent.

_CH = shutil.which("clickhouse")


def _parses(sql: str) -> subprocess.CompletedProcess[str]:
    assert _CH is not None
    return subprocess.run([_CH, "format"], input=sql, capture_output=True, text=True, timeout=20, check=False)


@pytest.mark.skipif(_CH is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("base", [None, "daily_20261212"])
def test_window_backup_sql_parses_with_clickhouse_format(base: str | None) -> None:
    sql = window_backup_sql("daily_20261213", ["20261201", "20261202"], base)
    result = _parses(sql)
    assert result.returncode == 0, result.stderr.splitlines()[:3]
    assert "EXCEPT TABLE" in result.stdout


# ── Review fixes (FIX FIRST round) ───────────────────────────


def test_legacy_cleanup_refused_when_chain_manifest_exists(env, monkeypatch, tmp_path: Path) -> None:
    # Chain mode switched off after a chain exists: age-based cleanup would orphan or
    # delete the chain, so the legacy path must refuse and touch nothing.
    full, incr = _n(_ago(20)), _n(_ago(19))
    _seed(tmp_path, full, incr)
    _write_manifest(tmp_path, [(full, "full", None, _ago(20)), (incr, "incremental", full, _ago(19))])
    client = FakeClient(history=[(full, "BACKUP_CREATED"), (incr, "BACKUP_CREATED")])

    ok, failures = _run(tmp_path, client, monkeypatch, chain=False, retain_days=1)

    assert ok is False
    assert "chain_manifest.json" in str(failures[0])
    assert client.commands == []
    assert _dirs(tmp_path) == [full, incr]
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost", retain_days=1, chain=False)
    with pytest.raises(BackupError, match="chain_manifest.json"):
        mgr._cleanup_old_backups()
    assert _dirs(tmp_path) == [full, incr]


def test_missing_chain_dir_plans_full_when_base_dir_missing(env, monkeypatch, tmp_path: Path) -> None:
    full, incr = _n(_ago(3)), _n(_ago(1))
    _seed(tmp_path, full)  # the newest incremental's directory is gone
    _write_manifest(tmp_path, [(full, "full", None, _ago(3)), (incr, "incremental", full, _ago(1))])
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert (ok, failures) == (True, [])
    assert client.commands == [FULL_SQL]
    assert _manifest(tmp_path)[-1]["kind"] == "full"
    assert _manifest(tmp_path)[-1]["base"] is None


def test_backup_script_passes_chain_flag_with_default_off() -> None:
    script = (Path(__file__).resolve().parents[2] / "scripts" / "clickhouse_backup.sh").read_text()
    assert '-e HFT_BACKUP_CHAIN="${HFT_BACKUP_CHAIN:-0}"' in script


def test_manifest_records_window_partitions_after_full(env, monkeypatch, tmp_path: Path) -> None:
    ok, _ = _run(tmp_path, FakeClient(), monkeypatch)

    assert ok is True
    assert _manifest(tmp_path)[-1]["partitions"] == PARTS


class RestoreClient:
    """Fake client for verify_restore: equal counts, records every query."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, Any]] = []
        self.commands: list[str] = []

    def command(self, sql: str) -> None:
        self.commands.append(sql)

    def query(self, sql: str, parameters: Any = None) -> MagicMock:
        self.queries.append((sql, parameters))
        result = MagicMock()
        result.result_rows = [("market_data",), ("orders",)] if "system.tables" in sql else [(7,)]
        return result


def test_verify_restore_compares_window_partitions_only_for_window_backup(monkeypatch, tmp_path: Path) -> None:
    name = "daily_20261212"
    (tmp_path / "chain_manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "backups": [
                    {
                        "name": name,
                        "kind": "full",
                        "base": None,
                        "day": "2026-12-12",
                        "status": "BACKUP_CREATED",
                        "partitions": PARTS,
                    }
                ],
            }
        )
    )
    client = RestoreClient()
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost", chain=True)

    result = mgr.verify_restore(name)

    assert result == {"market_data": (7, 7), "orders": (7, 7)}
    md = [(s, p) for s, p in client.queries if "market_data" in s and "count()" in s]
    assert md == [
        (
            "SELECT count() FROM hft.market_data WHERE _partition_id IN {partitions:Array(String)}",
            {"partitions": PARTS},
        ),
        (
            "SELECT count() FROM hft_restore_test.market_data WHERE _partition_id IN {partitions:Array(String)}",
            {"partitions": PARTS},
        ),
    ]
    orders = [s for s, _ in client.queries if "orders" in s]
    assert orders == ["SELECT count() FROM hft.orders", "SELECT count() FROM hft_restore_test.orders"]


def test_verify_restore_compares_whole_table_for_legacy_backup(monkeypatch, tmp_path: Path) -> None:
    client = RestoreClient()
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost")

    assert mgr.verify_restore("daily_20261101") == {"market_data": (7, 7), "orders": (7, 7)}
    assert ("SELECT count() FROM hft.market_data", None) in client.queries


def test_legacy_backups_kept_without_prune_opt_in(env, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("HFT_BACKUP_PRUNE_LEGACY", raising=False)
    legacy = [_n(_ago(3)), _n(_ago(2))]
    full = _n(_ago(1))
    _seed(tmp_path, *legacy, full)
    _write_manifest(tmp_path, [(full, "full", None, _ago(1))])

    ok, _ = _run(tmp_path, FakeClient(), monkeypatch)

    assert ok is True
    assert _dirs(tmp_path) == sorted([*legacy, full])


def test_save_manifest_fsyncs_file_then_directory(monkeypatch, tmp_path: Path) -> None:
    import os

    from hft_platform.ops.backup_chain import BackupRecord

    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append("fsync-dir" if Path(f"/proc/self/fd/{fd}").resolve() == tmp_path.resolve() else "fsync-file")
        real_fsync(fd)

    def replace(src: Any, dst: Any) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr("hft_platform.ops.backup.os.fsync", fsync)
    monkeypatch.setattr("hft_platform.ops.backup.os.replace", replace)
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost", chain=True)

    mgr._save_manifest([BackupRecord("daily_20261212", "full", None, date(2026, 12, 12), "BACKUP_CREATED")])

    assert events == ["fsync-file", "replace", "fsync-dir"]
    assert [r["name"] for r in _manifest(tmp_path)] == ["daily_20261212"]


# ── Review fixes (second round) ──────────────────────────────


def test_no_deletion_when_newest_chain_incomplete_on_disk(env, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HFT_BACKUP_PRUNE_LEGACY", "1")
    old_full, old_incr = _n(_ago(40)), _n(_ago(39))  # older chain, intact
    new_full, new_incr = _n(_ago(10)), _n(_ago(1))  # newest chain; new_incr directory is gone
    legacy = _n(_ago(50))
    _seed(tmp_path, old_full, old_incr, new_full, legacy)
    _write_manifest(
        tmp_path,
        [
            (old_full, "full", None, _ago(40)),
            (old_incr, "incremental", old_full, _ago(39)),
            (new_full, "full", None, _ago(10)),
            (new_incr, "incremental", new_full, _ago(1)),
        ],
    )
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert (ok, failures) == (True, [])
    assert client.commands == [FULL_SQL]  # the replacement FULL still runs
    assert _dirs(tmp_path) == sorted([old_full, old_incr, new_full, legacy])
    assert [r["name"] for r in _manifest(tmp_path)] == [old_full, old_incr, new_full, new_incr, "daily_20261213"]


def test_today_dir_not_in_manifest_refuses_before_backup(env, monkeypatch, tmp_path: Path) -> None:
    full = _n(_ago(1))
    _seed(tmp_path, full, "daily_20261213")  # e.g. today's legacy backup already ran
    (tmp_path / "daily_20261213" / ".backup").write_text("<config/>")
    _write_manifest(tmp_path, [(full, "full", None, _ago(1))])
    client = FakeClient()

    ok, failures = _run(tmp_path, client, monkeypatch)

    assert ok is False
    assert isinstance(failures[0], BackupError)
    assert "daily_20261213" in str(failures[0])
    assert client.commands == []
    assert _dirs(tmp_path) == sorted([full, "daily_20261213"])


@pytest.mark.parametrize("chain", [True, False])
def test_debris_loop_keeps_completed_backup_when_failed_only_history(env, monkeypatch, tmp_path: Path, chain) -> None:
    # After a ClickHouse restart, a rerun under an existing name records only
    # BACKUP_FAILED (BACKUP_ALREADY_EXISTS); the directory still holds a finished backup.
    done = _n(_ago(1))
    _seed(tmp_path, done)
    (tmp_path / done / ".backup").write_text("<config/>")
    client = FakeClient(history=[(done, "BACKUP_FAILED")])
    mgr = BackupManager(backup_dir=str(tmp_path), ch_host="localhost", retain_days=30, chain=chain)
    monkeypatch.setattr(BackupManager, "_client", lambda self: client)

    mgr._make_room(PARTS if chain else None)

    assert _dirs(tmp_path) == [done]


def test_backup_script_passes_prune_legacy_flag_with_default_off() -> None:
    script = (Path(__file__).resolve().parents[2] / "scripts" / "clickhouse_backup.sh").read_text()
    assert '-e HFT_BACKUP_PRUNE_LEGACY="${HFT_BACKUP_PRUNE_LEGACY:-0}"' in script
