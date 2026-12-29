"""2026-10-21: a ClickHouse backup outlived the HTTP read timeout and the escaped error skipped retention.

A synchronous BACKUP DATABASE that runs past the client's read timeout raises clickhouse-connect's
OperationalError, while the server still finishes the backup. The fake client stands in for the ClickHouse
server and its HTTP client only: it keeps a small state machine of system.backups and never decides what the
platform does with the answers.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

import _rig

SRC = _rig.pin_tree()

from clickhouse_connect.driver.exceptions import OperationalError

import hft_platform.ops.backup as backup_module
from hft_platform.ops.backup import BackupManager

TAIPEI = ZoneInfo("Asia/Taipei")
DISK_RE = re.compile(r"Disk\('backup_local', '(daily_\d{8})/'\)")


class FakeNotifier:
    """Notification channel: records what the platform reported."""

    def __init__(self):
        self.failures = []
        self.successes = []

    async def notify_backup_failed(self, date_str, error, last_success_date):
        self.failures.append(str(error))

    async def notify_backup_success(self, date_str, size_mb, duration_s, retained_count):
        self.successes.append(date_str)


class FakeResult:
    def __init__(self, rows):
        self.result_rows = rows


class FakeClickHouse:
    """ClickHouse server plus HTTP client: a sync backup past the read timeout still completes server-side."""

    def __init__(self, backup_root, read_timeout_s, server_duration_s):
        self.backup_root = backup_root
        self.read_timeout_s = read_timeout_s
        self.server_duration_s = server_duration_s
        self.rows = []
        self.clock = 0

    def _add_row(self, directory, status, ticks_left=0):
        self.clock += 1
        row = {
            "name": f"Disk('backup_local', '{directory}/')",
            "dir": directory,
            "status": status,
            "start": self.clock,
            "error": "",
            "ticks_left": ticks_left,
        }
        self.rows.append(row)
        return row

    def _finish(self, row):
        row["status"] = "BACKUP_CREATED"
        (self.backup_root / row["dir"]).mkdir(exist_ok=True)
        (self.backup_root / row["dir"] / "backup.bin").write_bytes(b"x")

    def seed_created(self, directory):
        self._finish(self._add_row(directory, "CREATING_BACKUP"))

    def _tick(self):
        """Server progress: each status poll advances in-flight backups by one step."""
        for row in self.rows:
            if row["status"] == "CREATING_BACKUP" and row["ticks_left"] > 0:
                row["ticks_left"] -= 1
                if row["ticks_left"] == 0:
                    self._finish(row)

    def command(self, sql, parameters=None):
        match = DISK_RE.search(sql)
        if not sql.startswith("BACKUP DATABASE") or not match:
            raise RuntimeError(f"unmodelled command: {sql}")
        directory = match.group(1)
        if sql.rstrip().endswith("ASYNC"):
            self._add_row(directory, "CREATING_BACKUP", ticks_left=1)
            return None
        row = self._add_row(directory, "CREATING_BACKUP")
        self._finish(row)
        if self.server_duration_s > self.read_timeout_s:
            raise OperationalError(f"HTTP read timed out after {self.read_timeout_s:.0f} s")
        return None

    def query(self, sql, parameters=None):
        if "system.disks" in sql:
            return FakeResult([("backup_local",)])
        if "system.parts" in sql:
            return FakeResult([(0,)])
        if "status = 'CREATING_BACKUP'" in sql:
            return FakeResult([(index, row["name"], "CREATING_BACKUP") for index, row in enumerate(self.rows) if row["status"] == "CREATING_BACKUP"])
        if "WHERE name" in sql:
            self._tick()
            matches = sorted((r for r in self.rows if r["name"] == parameters["name"]), key=lambda r: r["start"], reverse=True)
            return FakeResult([(matches[0]["status"], matches[0]["error"])] if matches else [])
        if "FROM system.backups" in sql:
            self._tick()
            return FakeResult([(row["name"], row["status"]) for row in self.rows])
        raise RuntimeError(f"unmodelled query: {sql}")


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    os.environ["HFT_BACKUP_ENABLED"] = "1"
    chain = _rig.Chain()
    now = dt.datetime.now(tz=TAIPEI)
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        backup_root = Path(temp) / "backups"
        backup_root.mkdir()
        old_names = []
        for age in inputs["old_backup_ages_days"]:
            name = f"daily_{(now - dt.timedelta(days=age)).strftime('%Y%m%d')}"
            (backup_root / name).mkdir()
            (backup_root / name / "backup.bin").write_bytes(b"x")
            old_names.append(name)
        server = FakeClickHouse(backup_root, inputs["backup_read_timeout_s"], inputs["server_backup_duration_s"])
        for name in old_names:
            server.seed_created(name)
        backup_module._get_ch_client = lambda host, port, user, password: server
        notifier = FakeNotifier()
        manager = BackupManager(
            retain_days=inputs["retain_days"],
            backup_dir=str(backup_root),
            notifier=notifier,
            ch_host="localhost",
            ch_port=8123,
            ch_user="replay",
            ch_password="",
        )
        escaped = None
        try:
            manager.run_daily()
        except Exception as exc:
            escaped = exc
        remaining_old = sum(1 for name in old_names if (backup_root / name).is_dir())
    error_escaped = isinstance(escaped, OperationalError)
    chain.mark("OperationalError escapes run_daily", error_escaped)
    chain.mark("retention never runs", remaining_old == len(old_names))
    _rig.emit(
        SRC,
        chain,
        {
            "error_escaped_run_daily": error_escaped,
            "failure_reported": bool(notifier.failures),
            "old_backups_remaining": remaining_old,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
