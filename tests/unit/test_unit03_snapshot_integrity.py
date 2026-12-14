"""An incomplete gateway session cannot be mistaken for a clean restart."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hft_platform.gateway.dedup import IdempotencyStore


def _store(path: Path) -> IdempotencyStore:
    return IdempotencyStore(window_size=4, persist_enabled=True, persist_path=str(path))


def _save(path: Path) -> None:
    store = _store(path)
    for key in ("first", "second"):
        assert store.check_or_reserve_protected(key) is None
    store.commit("first", True, "OK", 1)
    store.persist()


@pytest.mark.parametrize("damage", ["empty", "truncate", "append", "substitute", "missing", "older"])
def test_snapshot_loss_or_valid_json_substitution_blocks_fresh_risk(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "orders.jsonl"
    _save(path)
    original = path.read_bytes()
    if damage == "older":
        previous = _store(path)
        previous.load()
        assert previous.check_or_reserve_protected("third") is None
        previous.persist()
        path.write_bytes(original)
    elif damage == "missing":
        path.rename(tmp_path / "moved")
    else:
        path.write_bytes(
            {
                "empty": b"",
                "truncate": original.splitlines(keepends=True)[0],
                "append": original + original[: original.index(b"\n") + 1].replace(b"first", b"other"),
                "substitute": original.replace(b"second", b"second2"),
            }[damage]
        )
    damaged = path.read_bytes() if path.exists() else None
    recovered = _store(path)
    recovered.load()
    assert recovered.check_or_reserve_protected("fresh").reason_code == "DEDUP_CAPACITY"
    recovered.persist()
    assert (path.read_bytes() if path.exists() else None) == damaged


def test_clean_gateway_session_restores_pending_and_committed_keys(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    owner = _store(path)
    owner.load(start_session=True)
    assert owner.check_or_reserve_protected("pending") is None
    assert owner.check_or_reserve_protected("done") is None
    owner.commit("done", True, "OK", 1)
    owner.persist()
    after = _store(path)
    after.load(start_session=True)
    assert after.check_or_reserve_protected("pending").approved is None
    assert after.check_or_reserve_protected("done").approved is True
    assert after.check_or_reserve_protected("fresh") is None


def test_previous_process_exit_before_snapshot_blocks_replay(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    _save(path)
    program = """
import os, sys
from hft_platform.gateway.dedup import IdempotencyStore
store = IdempotencyStore(persist_enabled=True, persist_path=sys.argv[1])
store.load(start_session=True)
assert store.check_or_reserve_protected('unsaved') is None
os._exit(37)
"""
    result = subprocess.run([sys.executable, "-c", program, str(path)], timeout=15)
    assert result.returncode == 37
    after = _store(path)
    after.load(start_session=True)
    assert after.check_or_reserve_protected("unsaved").reason_code == "DEDUP_CAPACITY"


def test_competing_session_cannot_clear_owner_or_replace_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    owner = _store(path)
    owner.load(start_session=True)
    assert owner.check_or_reserve_protected("pending") is None
    for _ in range(2):
        competitor = _store(path)
        competitor.load(start_session=True)
        assert competitor.check_or_reserve_protected("pending").reason_code == "DEDUP_CAPACITY"
        competitor.persist()
    assert not path.exists()
    owner.persist()
    after = _store(path)
    after.load(start_session=True)
    assert after.check_or_reserve_protected("pending").approved is None


def test_failed_shutdown_rename_never_reopens_prior_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "orders.jsonl"
    _save(path)
    owner = _store(path)
    owner.load(start_session=True)
    assert owner.check_or_reserve_protected("unsaved") is None

    def fail(*args):
        raise OSError("rename failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "rename", fail)
        owner.persist()
    recovered = _store(path)
    recovered.load(start_session=True)
    assert recovered.check_or_reserve_protected("unsaved").reason_code == "DEDUP_CAPACITY"


@pytest.mark.parametrize("kind", ["legacy", "link", "invalid_manifest", "disabled"])
def test_unverified_session_cannot_admit_new_keys(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "orders.jsonl"
    if kind == "legacy":
        path.write_bytes(b'{"key":"old","approved":true,"reason_code":"OK","cmd_id":1}\n')
    elif kind == "link":
        path.symlink_to(tmp_path / "missing")
    elif kind == "invalid_manifest":
        _save(path)
        (tmp_path / "orders.jsonl.manifest").write_bytes(b"{}")
    store = IdempotencyStore(persist_enabled=kind != "disabled", persist_path=str(path))
    store.load(start_session=True)
    assert store.recovery_incomplete
    assert store.check_or_reserve_protected("fresh").reason_code == "DEDUP_CAPACITY"


def test_verified_empty_snapshot_can_start_a_session(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    _store(path).persist()
    owner = _store(path)
    owner.load(start_session=True)
    assert owner.check_or_reserve_protected("fresh") is None
    owner.persist()
    assert owner.check_or_reserve_protected("after-close").reason_code == "DEDUP_CAPACITY"


def test_stale_writer_cannot_replace_an_active_session(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    _save(path)
    stale = _store(path)
    stale.load()
    owner = _store(path)
    owner.load(start_session=True)
    stale.persist()
    assert stale.recovery_incomplete
    assert owner.check_or_reserve_protected("fresh") is None
    owner.persist()
    recovered = _store(path)
    recovered.load(start_session=True)
    assert recovered.check_or_reserve_protected("fresh").approved is None


def test_session_claim_rechecks_manifest_under_lock(tmp_path: Path) -> None:
    from hft_platform.gateway.dedup_snapshot import DedupSnapshot

    path = tmp_path / "orders.jsonl"
    stale = DedupSnapshot(str(path))
    assert list(stale.read(require_manifest=True)) == []
    _store(path).load(start_session=True)
    with pytest.raises(ValueError, match="session changed"):
        stale.begin()


def test_short_snapshot_write_preserves_active_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "orders.jsonl"
    owner = _store(path)
    owner.load(start_session=True)
    assert owner.check_or_reserve_protected("unsaved") is None
    real_open = os.fdopen

    def short_write(fd, mode):
        stream = real_open(fd, mode)
        stream.write = lambda row: len(row) - 1
        return stream

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fdopen", short_write)
        owner.persist()
    assert not path.exists()
    after = _store(path)
    after.load(start_session=True)
    assert after.check_or_reserve_protected("unsaved").reason_code == "DEDUP_CAPACITY"


def test_offline_legacy_read_does_not_authorize_gateway_start(tmp_path: Path) -> None:
    path = tmp_path / "orders.jsonl"
    _save(path)
    path.with_name(path.name + ".manifest").rename(tmp_path / "old")
    offline = _store(path)
    offline.load()
    assert offline.check_or_reserve_protected("first").reason_code == "OK"
    gateway = _store(path)
    gateway.load(start_session=True)
    assert gateway.check_or_reserve_protected("fresh").reason_code == "DEDUP_CAPACITY"


def test_manifest_publish_requires_exact_readback(tmp_path: Path, monkeypatch) -> None:
    from hft_platform.gateway import dedup_snapshot

    path = tmp_path / "orders.jsonl"
    monkeypatch.setattr(dedup_snapshot, "atomic_write_json", lambda dest, data: dest.write_bytes(b"{}"))
    gateway = _store(path)
    gateway.load(start_session=True)
    assert gateway.check_or_reserve_protected("fresh").reason_code == "DEDUP_CAPACITY"
