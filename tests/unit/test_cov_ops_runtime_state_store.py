"""Coverage tests for hft_platform.ops.runtime_state_store fail-closed branches."""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from hft_platform.ops import runtime_state_store as store


def test_assert_platform_latch_readable_ignores_non_dict_platform_section(tmp_path: Path) -> None:
    """A non-object platform is rejected by the caller; the field check itself must not crash."""
    path = tmp_path / "runtime_state.json"

    assert store._assert_platform_latch_readable(path, None) is None
    assert store._assert_platform_latch_readable(path, "halted") is None


@pytest.mark.parametrize("platform", [{}, {"manual_rearm_required": None}, {"manual_rearm_required": "yes"}])
def test_assert_platform_latch_readable_rejects_non_bool_flag(tmp_path: Path, platform: dict) -> None:
    with pytest.raises(store.RuntimeStateUnreadable, match="not a bool"):
        store._assert_platform_latch_readable(tmp_path / "runtime_state.json", platform)


def test_assert_platform_latch_readable_accepts_bool_flag(tmp_path: Path) -> None:
    assert store._assert_platform_latch_readable(tmp_path / "s.json", {"manual_rearm_required": True}) is None


def test_fsync_directory_reraises_open_errors_that_are_not_unsupported(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        store.fsync_directory(tmp_path / "does_not_exist")


def test_fsync_directory_reraises_eio_from_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_open(*_args: object, **_kwargs: object) -> int:
        raise OSError(errno.EIO, "io error")

    monkeypatch.setattr(store.os, "open", fake_open)

    with pytest.raises(OSError) as excinfo:
        store.fsync_directory(tmp_path)

    assert excinfo.value.errno == errno.EIO


@pytest.mark.parametrize("code", sorted(store._DIR_OPEN_UNSUPPORTED))
def test_fsync_directory_tolerates_unsupported_open_errno(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    def fake_open(*_args: object, **_kwargs: object) -> int:
        raise OSError(code, "unsupported")

    monkeypatch.setattr(store.os, "open", fake_open)

    assert store.fsync_directory(tmp_path) is None


def test_exclusive_lock_times_out_while_another_holder_has_it_and_leaves_state_untouched(tmp_path: Path) -> None:
    path = tmp_path / "runtime_state.json"
    original = json.dumps({"platform": {"manual_rearm_required": True, "reason": "halt"}, "strategies": {}})
    path.write_text(original, encoding="utf-8")

    with store.exclusive_lock(path):
        with pytest.raises(store.RuntimeStateLockTimeout, match="could not acquire"):
            with store.locked_state(path, timeout_s=0.0) as state:
                state["platform"]["manual_rearm_required"] = False

    assert path.read_text(encoding="utf-8") == original


def test_exclusive_lock_is_reacquirable_after_release(tmp_path: Path) -> None:
    path = tmp_path / "runtime_state.json"

    with store.exclusive_lock(path):
        with pytest.raises(store.RuntimeStateLockTimeout):
            with store.exclusive_lock(path, timeout_s=0.0):
                raise AssertionError("a held lock must not be acquired twice")

    reacquired = []
    with store.exclusive_lock(path, timeout_s=0.0):
        reacquired.append(True)

    assert reacquired == [True]
