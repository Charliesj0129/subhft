"""A stop whose file cannot be read is still released by the command that ``hft risk latches`` points to."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.cli import _risk
from hft_platform.risk import halt_causes


@pytest.mark.parametrize("name", ["daily_loss", "recorder_data_loss"])
def test_rearm_confirms_a_damaged_cause(monkeypatch, tmp_path, name: str) -> None:
    monkeypatch.setenv("HFT_HALT_CAUSE_DIR", str(tmp_path / "causes"))
    monkeypatch.setenv("HFT_MANUAL_LATCH_DIR", str(tmp_path / "latches"))
    (tmp_path / "causes").mkdir()
    (tmp_path / "causes" / f"{name}.json").write_text("{")
    causes = halt_causes.HaltCauses(cooldown_ns=0)
    causes.restore()
    shown = halt_causes.stored()[name]

    _risk.cmd_risk_rearm(SimpleNamespace(latch=name, token=shown.token, reason="reviewed", adopt_broker=False))

    assert causes.releasable({}, causes.sync(), lambda _cause: True)
