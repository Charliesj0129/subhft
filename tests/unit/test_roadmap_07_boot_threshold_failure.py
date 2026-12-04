"""Risk startup must not silently discard configured StormGuard thresholds."""

import asyncio

import pytest

from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard


@pytest.mark.parametrize("method", ["config_has_thresholds", "reload_thresholds"])
def test_risk_startup_aborts_when_stormguard_config_fails(tmp_path, monkeypatch, method):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\nrisk:\n  latency_warm_us: 7000\n")

    def fail(*_args):
        raise ValueError("threshold unavailable")

    monkeypatch.setattr(StormGuard, method, fail)
    with pytest.raises(ValueError, match="threshold unavailable"):
        RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)


def test_risk_startup_applies_valid_stormguard_threshold(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\nrisk:\n  latency_warm_us: 7000\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    assert engine.storm_guard.thresholds.latency_warm_us == 7000


def test_risk_startup_aborts_on_invalid_stormguard_threshold(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\nrisk:\n  latency_warm_us: invalid\n")
    with pytest.raises(ValueError):
        RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
