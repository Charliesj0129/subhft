from __future__ import annotations

from pathlib import Path

import pytest

from hft_platform.risk import kill_switch


def test_kill_switch_rejects_stale_token_when_activation_timestamp_repeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = str(tmp_path / "kill_switch")
    monkeypatch.setattr(kill_switch.timebase, "now_ns", lambda: 123)
    kill_switch.activate("stop", actor="operator", path=path)
    old_token = kill_switch.current_token(path)
    assert old_token is not None
    kill_switch.activate("stop", actor="operator", path=path)
    new_token = kill_switch.current_token(path)
    assert new_token is not None
    with pytest.raises(ValueError, match="does not match"):
        kill_switch.release(token=old_token, reason="resume", actor="operator", path=path)
    assert kill_switch.is_active(path)
    assert new_token != old_token


def test_default_release_preserves_concurrent_legacy_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    primary = str(tmp_path / "primary" / "kill_switch")
    legacy = str(tmp_path / "legacy" / "kill_switch")
    monkeypatch.delenv(kill_switch.PATH_ENV, raising=False)
    monkeypatch.setattr(kill_switch, "DEFAULT_PATH", primary)
    monkeypatch.setattr(kill_switch, "LEGACY_PATHS", (legacy,))
    kill_switch.activate("old", actor="operator", path=legacy)
    token = kill_switch.current_token()
    assert token is not None
    started = threading.Event()
    finished = threading.Event()

    def activate_again() -> None:
        started.set()
        try:
            kill_switch.activate("new", actor="operator", path=legacy)
        finally:
            finished.set()

    thread = threading.Thread(target=activate_again, daemon=True)
    append = kill_switch.release_audit.append

    def interleaved_append(*args: object, **kwargs: object) -> None:
        thread.start()
        assert started.wait(1)

        finished.wait(0.05)
        append(*args, **kwargs)

    monkeypatch.setattr(kill_switch.release_audit, "append", interleaved_append)
    assert kill_switch.release(token=token, reason="resume", actor="operator")
    thread.join(2)
    assert not thread.is_alive()
    assert kill_switch.is_active(legacy)
    assert kill_switch.read_reason(legacy) == "new"
