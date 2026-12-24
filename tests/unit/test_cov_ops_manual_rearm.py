"""Coverage tests for ManualRearmGate.rearm_platform live-controller bridge failures."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hft_platform.ops import manual_rearm
from hft_platform.ops.manual_rearm import ManualRearmGate


def _latched_gate(tmp_path: Path) -> ManualRearmGate:
    state_path = tmp_path / "runtime_state.json"
    state_path.write_text(
        json.dumps(
            {
                "platform": {"manual_rearm_required": True, "reason": "clickhouse_unhealthy", "latch_id": "L1"},
                "strategies": {},
            }
        ),
        encoding="utf-8",
    )
    return ManualRearmGate(state_path=state_path)


def test_rearm_platform_persists_clear_and_warns_when_live_controller_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gate = _latched_gate(tmp_path)
    fake_logger = MagicMock()
    monkeypatch.setattr(manual_rearm, "logger", fake_logger)
    monkeypatch.setattr(manual_rearm, "try_force_clear_shared_controller", lambda **_k: False)

    gate.rearm_platform(token=gate.platform_token(), reason="conditions safe", actor="alice")

    platform = json.loads(gate.state_path.read_text(encoding="utf-8"))["platform"]
    assert platform["manual_rearm_required"] is False
    assert platform["reason"] is None
    assert "latch_id" not in platform
    assert isinstance(platform["rearm_requested_at"], (int, float))
    events = [call.args[0] for call in fake_logger.warning.call_args_list]
    assert events == ["manual_rearm_ipc_unreachable"]
    audit = (tmp_path / manual_rearm.REARM_AUDIT_FILE).read_text(encoding="utf-8").splitlines()
    assert json.loads(audit[0])["actor"] == "alice"


def test_rearm_platform_swallows_controller_bridge_error_but_keeps_persisted_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gate = _latched_gate(tmp_path)
    fake_logger = MagicMock()
    monkeypatch.setattr(manual_rearm, "logger", fake_logger)

    def explode(**_kwargs: object) -> bool:
        raise RuntimeError("controller registry broke")

    monkeypatch.setattr(manual_rearm, "try_force_clear_shared_controller", explode)

    gate.rearm_platform(token=gate.platform_token(), reason="conditions safe", actor="alice")

    assert json.loads(gate.state_path.read_text(encoding="utf-8"))["platform"]["manual_rearm_required"] is False
    fake_logger.warning.assert_called_once_with("manual_rearm_ipc_error", error="controller registry broke")


def test_rearm_platform_with_stale_token_changes_nothing_and_skips_the_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gate = _latched_gate(tmp_path)
    before = gate.state_path.read_text(encoding="utf-8")
    bridge = MagicMock(return_value=True)
    monkeypatch.setattr(manual_rearm, "try_force_clear_shared_controller", bridge)

    with pytest.raises(ValueError, match="does not match the current latch"):
        gate.rearm_platform(token="stale-token", reason="conditions safe", actor="alice")

    assert gate.state_path.read_text(encoding="utf-8") == before
    bridge.assert_not_called()
    assert not (tmp_path / manual_rearm.REARM_AUDIT_FILE).exists()
