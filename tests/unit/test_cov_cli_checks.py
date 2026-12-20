"""Coverage tests for hft_platform.cli._checks: the WAL backlog counter."""

from __future__ import annotations

import pytest

from hft_platform.cli import _checks


@pytest.mark.parametrize(
    ("wal_count", "max_files", "expected_ok"),
    [
        (0, 100, True),
        (3, 100, True),
        (5, 5, True),
        (6, 5, False),
    ],
)
def test_wal_backlog_compares_wal_file_count_to_the_limit(tmp_path, monkeypatch, wal_count, max_files, expected_ok):
    for index in range(wal_count):
        (tmp_path / f"segment_{index}.wal").write_text("x")
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))

    result = _checks.check_wal_backlog(max_files=max_files)

    assert result == {
        "name": "wal_backlog",
        "ok": expected_ok,
        "detail": f"files={wal_count} (max={max_files})",
    }


def test_wal_backlog_ignores_files_without_the_wal_suffix(tmp_path, monkeypatch):
    (tmp_path / "a.wal").write_text("x")
    (tmp_path / "b.wal.tmp").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    (tmp_path / "sub.wal").mkdir()
    monkeypatch.setenv("HFT_WAL_DIR", str(tmp_path))

    result = _checks.check_wal_backlog(max_files=1)

    assert result["detail"] == "files=2 (max=1)"
    assert result["ok"] is False


def test_wal_backlog_without_a_directory_is_ok_and_names_the_path(tmp_path, monkeypatch):
    missing = tmp_path / "absent"
    monkeypatch.setenv("HFT_WAL_DIR", str(missing))

    result = _checks.check_wal_backlog()

    assert result == {"name": "wal_backlog", "ok": True, "detail": f"no wal dir: {missing}"}
