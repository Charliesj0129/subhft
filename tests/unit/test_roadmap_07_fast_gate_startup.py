"""An explicitly enabled FastGate must not silently disappear at startup."""

import asyncio
import sys
from unittest.mock import Mock

import pytest

from hft_platform.risk.engine import RiskEngine


@pytest.mark.parametrize("failure", [ImportError("unavailable"), OSError("unavailable"), RuntimeError("unavailable")])
def test_enabled_fast_gate_startup_failure_aborts_engine(tmp_path, monkeypatch, failure):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults: {}\n")
    monkeypatch.setenv("HFT_RISK_FAST_GATE", "1")
    if isinstance(failure, ImportError):
        monkeypatch.setitem(sys.modules, "hft_platform.risk.fast_gate", None)
    else:
        from hft_platform.risk import fast_gate

        monkeypatch.setattr(fast_gate, "FastGate", Mock(side_effect=failure))
    with pytest.raises(type(failure)):
        RiskEngine(str(config), asyncio.Queue(), asyncio.Queue())


def test_disabled_fast_gate_does_not_require_gate_module(tmp_path, monkeypatch):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults: {}\n")
    monkeypatch.setenv("HFT_RISK_FAST_GATE", "0")
    monkeypatch.setitem(sys.modules, "hft_platform.risk.fast_gate", None)
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue())
    assert engine._fast_gate is None
