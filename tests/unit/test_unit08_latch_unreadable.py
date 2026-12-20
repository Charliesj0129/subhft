from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.risk import kill_switch, latch_presence, manual_latches


def test_kill_switch_broken_symlink_remains_active(tmp_path: Path) -> None:
    path = tmp_path / "kill_switch"
    path.symlink_to(tmp_path / "missing")
    assert kill_switch.is_active(str(path))
    assert kill_switch.current_token(str(path)) == "unreadable"


def test_manual_latch_broken_symlink_remains_active(tmp_path: Path) -> None:
    path = tmp_path / f"{manual_latches.DAILY_LOSS}.json"
    path.symlink_to(tmp_path / "missing")
    assert manual_latches.active(tmp_path) == {manual_latches.DAILY_LOSS: "unreadable"}
    assert manual_latches.tokens(tmp_path) == {manual_latches.DAILY_LOSS: "unreadable"}


def test_broken_latch_directory_symlink_does_not_clear_stops(tmp_path: Path) -> None:
    directory = tmp_path / "latches"
    directory.symlink_to(tmp_path / "missing", target_is_directory=True)
    assert kill_switch.is_active(str(directory / "kill_switch"))
    assert manual_latches.active(directory) == {name: "unreadable" for name in manual_latches.LATCH_NAMES}


def test_manual_latch_unreadable_record_cannot_auto_release(tmp_path: Path) -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    path = tmp_path / f"{name}.json"
    path.write_text("{invalid", encoding="utf-8")
    released = manual_latches.release_when(
        name, lambda _record: True, reason="books match", actor="engine", directory=tmp_path
    )
    assert not released
    assert manual_latches.active(tmp_path) == {name: "unreadable"}
    assert not (tmp_path / manual_latches.AUDIT_FILE).exists()


@pytest.mark.parametrize("contents", ["{}", '{"latch": "daily_loss"}', "[]"])
def test_manual_latch_damaged_record_cannot_auto_release(tmp_path: Path, contents: str) -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    path = tmp_path / f"{name}.json"
    path.write_text(contents, encoding="utf-8")
    assert not manual_latches.release_when(
        name, lambda _record: True, reason="books match", actor="engine", directory=tmp_path
    )
    assert path.exists()


def test_latch_lookup_permission_error_is_not_treated_as_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "kill_switch"
    real_lstat = latch_presence.os.lstat

    def denied(candidate: str | Path, *args: object, **kwargs: object):
        if str(candidate) == str(path):
            raise PermissionError("denied")
        return real_lstat(candidate, *args, **kwargs)

    monkeypatch.setattr(latch_presence.os, "lstat", denied)
    assert kill_switch.is_active(str(path))
