"""Ambiguous evidence must never authorize removal of a durable stop."""

from pathlib import Path

import pytest

from hft_platform.risk import kill_switch, manual_latches


@pytest.mark.parametrize("decision", ["false", 1, object(), None, False, True])
def test_only_explicit_approval_releases_manual_latch(tmp_path: Path, decision: object) -> None:
    name = manual_latches.DAILY_LOSS
    manual_latches.activate(name, "loss", actor="engine", directory=tmp_path)
    released = manual_latches.release_when(
        name, lambda _: decision, actor="engine", reason="rolled", directory=tmp_path
    )
    assert released is (decision is True)
    assert (name in manual_latches.active(tmp_path)) is not released
    assert (tmp_path / manual_latches.AUDIT_FILE).exists() is released


@pytest.mark.parametrize(
    "field",
    [
        '"timestamp_ns":0',
        '"timestamp_ns":-1',
        '"timestamp_ns":999,"timestamp_ns":1',
        '"timestamp_ns":1,"generation":null',
    ],
)
def test_invalid_latch_identity_blocks_automatic_release(tmp_path: Path, field: str) -> None:
    name = manual_latches.DAILY_LOSS
    path = tmp_path / f"{name}.json"
    path.write_text('{"latch":"daily_loss","reason":"loss","actor":"engine",' + field + "}")
    assert not manual_latches.release_when(
        name, lambda record: record["timestamp_ns"] < 5, reason="rolled", actor="engine", directory=tmp_path
    )
    assert path.exists()
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()


def test_duplicate_kill_switch_actor_cannot_authorize_release(tmp_path: Path) -> None:
    path = tmp_path / "stop"
    path.write_text('{"actor":"engine","actor":"cli","reason":"stop"}')
    token = kill_switch.current_token(str(path))
    with pytest.raises(ValueError):
        kill_switch.release(token=token or "", reason="reviewed", actor="operator", path=str(path))
    assert kill_switch.is_active(str(path))
    assert not (tmp_path / kill_switch.AUDIT_FILE).exists()
    with pytest.raises(ValueError):
        kill_switch.read_payload(str(path))


def test_symlink_cannot_substitute_another_stop_for_release(tmp_path: Path) -> None:
    name = manual_latches.DAILY_LOSS
    source = tmp_path / "other"
    assert manual_latches.activate(name, "loss", actor="engine", directory=source)
    path = tmp_path / f"{name}.json"
    path.symlink_to(source / path.name)
    assert not manual_latches.release_when(name, lambda _: True, actor="engine", reason="roll", directory=tmp_path)
    assert path.is_symlink()
    assert manual_latches.active(tmp_path) == {name: "unreadable"}


def test_release_requires_an_attributable_actor(tmp_path: Path) -> None:
    path = str(tmp_path / "stop")
    kill_switch.activate("stop", actor="engine", path=path)
    with pytest.raises(ValueError, match="actor"):
        kill_switch.release(path=path, token=kill_switch.current_token(path) or "", reason="reviewed", actor="  ")
    assert kill_switch.is_active(path)
    assert not (tmp_path / kill_switch.AUDIT_FILE).exists()


def test_audit_directory_sync_failure_preserves_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import stat

    path = str(tmp_path / "stop")
    kill_switch.activate("stop", actor="engine", path=path)
    sync = os.fsync

    def fail_directory(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            assert kill_switch.is_active(path)
            raise OSError("audit directory unavailable")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(OSError, match="audit directory unavailable"):
        kill_switch.release(path=path, token=kill_switch.current_token(path) or "", reason="reviewed", actor="op")
    assert kill_switch.is_active(path)


@pytest.mark.parametrize("kind", ["fifo", "deep_json"])
def test_invalid_stop_stays_active_without_blocking_supervisor(tmp_path: Path, kind: str) -> None:
    import os

    path = tmp_path / "stop"
    if kind == "fifo":
        os.mkfifo(path)
    else:
        depth = 10_000
        path.write_text("[" * depth + "]" * depth)
    assert kill_switch.is_active(str(path))
    assert kill_switch.current_token(str(path)) == "unreadable"
    with pytest.raises(ValueError, match="unreadable"):
        kill_switch.release(token="unreadable", actor="operator", reason="reviewed", path=str(path))
    assert path.exists()
