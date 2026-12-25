"""A WAL file kept for retry is loaded later, even when newer files got through first."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hft_platform.recorder import _loader_wal as loader_wal
from hft_platform.recorder.loader import WALLoaderService

OLDER = "orders_1700000000000000001.jsonl"
NEWER = "orders_1700000000000000002.jsonl"
LATE = "orders_1700000000000000000.jsonl"


def _wal_file(root: Path, name: str) -> None:
    path = root / name
    path.write_text(json.dumps({"order_id": name}) + "\n", encoding="utf-8")
    os.utime(path, (1_700_000_000, 1_700_000_000))


@pytest.fixture
def loader(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_WAL_LOADER_CONCURRENCY", "1")
    monkeypatch.setenv("HFT_WAL_STRICT_ORDER", "1")
    root = tmp_path / "wal"
    root.mkdir()
    service = WALLoaderService(wal_dir=str(root), archive_dir=str(root / "archive"))
    os.makedirs(service.archive_dir, exist_ok=True)
    service.ch_client = object()
    return service


@pytest.mark.parametrize("failure", ["refused", "raised", "disconnected"])
def test_a_file_kept_after_a_failure_loads_on_the_next_pass(loader, monkeypatch, failure) -> None:
    root = Path(loader.wal_dir)
    _wal_file(root, OLDER)
    _wal_file(root, NEWER)
    broken = {OLDER}

    def replay(_svc, _path, name) -> bool:
        if name not in broken:
            return True
        if failure == "raised":
            raise RuntimeError("no locator available")
        if failure == "disconnected":
            raise ConnectionError("clickhouse")
        return False

    monkeypatch.setattr(loader_wal, "_replay_json_file", replay)
    loader_wal.process_files(loader, force=True)
    assert (root / OLDER).exists()
    broken.clear()
    loader_wal.process_files(loader, force=True)

    assert sorted(p.name for p in Path(loader.archive_dir).glob("orders_*")) == [OLDER, NEWER]
    assert not list(root.glob("corrupt/orders_*"))
    assert not loader._retained_files


def test_a_file_that_first_appears_after_a_newer_one_is_still_quarantined(loader, monkeypatch) -> None:
    root = Path(loader.wal_dir)
    monkeypatch.setattr(loader_wal, "_replay_json_file", lambda *_: True)
    _wal_file(root, NEWER)
    loader_wal.process_files(loader, force=True)
    _wal_file(root, LATE)
    loader_wal.process_files(loader, force=True)

    assert not (root / LATE).exists()
    assert not (Path(loader.archive_dir) / LATE).exists()
    assert not loader._retained_files
