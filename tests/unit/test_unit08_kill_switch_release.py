from __future__ import annotations

import pytest

from hft_platform.risk import kill_switch


def test_kill_switch_deactivate_requires_authorized_release(tmp_path) -> None:
    path = str(tmp_path / "kill_switch")
    kill_switch.activate("operator stop", actor="operator", path=path)

    with pytest.raises(TypeError):
        kill_switch.deactivate(path)
    assert kill_switch.is_active(path)

    with pytest.raises(ValueError):
        kill_switch.deactivate(path, token="wrong", reason="resume", actor="operator")
    assert kill_switch.is_active(path)

    token = kill_switch.current_token(path)
    assert token is not None
    assert kill_switch.deactivate(path, token=token, reason="resume", actor="operator")
    assert not kill_switch.is_active(path)
    assert (tmp_path / kill_switch.AUDIT_FILE).exists()


def test_kill_switch_deactivate_rejects_stale_token(tmp_path) -> None:
    path = str(tmp_path / "kill_switch")
    kill_switch.activate("first stop", actor="operator", path=path)
    old_token = kill_switch.current_token(path)
    assert old_token is not None
    kill_switch.activate("new stop", actor="operator", path=path)

    with pytest.raises(ValueError):
        kill_switch.deactivate(path, token=old_token, reason="resume", actor="operator")
    assert kill_switch.is_active(path)
    assert kill_switch.read_reason(path) == "new stop"


def test_kill_switch_deactivate_keeps_latch_if_audit_fails(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = str(tmp_path / "kill_switch")
    kill_switch.activate("stop", actor="operator", path=path)
    token = kill_switch.current_token(path)
    assert token is not None

    def fail_audit(*_args, **_kwargs):
        raise OSError("audit unavailable")

    monkeypatch.setattr(kill_switch.release_audit, "append", fail_audit)
    with pytest.raises(OSError, match="audit unavailable"):
        kill_switch.deactivate(path, token=token, reason="resume", actor="operator")
    assert kill_switch.is_active(path)
