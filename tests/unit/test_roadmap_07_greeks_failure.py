"""An enabled Greeks limit cannot approve without a usable risk snapshot."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


@pytest.mark.parametrize("snapshot", [None, "error", float("nan"), float("inf")])
def test_greeks_enabled_rejects_unavailable_or_nonfinite_snapshot(tmp_path, snapshot):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\ngreeks_limits:\n  enabled: true\n")

    def simulate(_intent):
        if snapshot == "error":
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(net_delta=snapshot, net_gamma=0.0, net_theta_ntd=0.0, net_vega_ntd=0.0)

    provider = SimpleNamespace(simulated_greeks_after=simulate)
    engine = RiskEngine(
        str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0, greeks_provider=provider
    )
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    cancel = OrderIntent(2, "s", "TXF", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code == "GREEKS_UNAVAILABLE"
    assert engine.evaluate(cancel).approved


def test_greeks_enabled_rejects_when_provider_missing(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\ngreeks_limits:\n  enabled: true\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).reason_code == "GREEKS_UNAVAILABLE"


def test_greeks_limit_reload_enforces_new_threshold(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\ngreeks_limits:\n  enabled: false\n")
    provider = SimpleNamespace(
        simulated_greeks_after=lambda _: SimpleNamespace(
            net_delta=2.0, net_gamma=0.0, net_theta_ntd=0.0, net_vega_ntd=0.0
        )
    )
    engine = RiskEngine(
        str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0, greeks_provider=provider
    )
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved
    engine.on_config_reload(
        {"global_defaults": {"max_position_lots": 1}, "greeks_limits": {"enabled": True, "net_delta_lots": 1}}
    )
    assert engine.evaluate(intent).reason_code == "GREEKS_DELTA_LIMIT"


def test_greeks_limit_reload_without_provider_rejects_opening(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved
    engine.on_config_reload({"global_defaults": {"max_position_lots": 1}, "greeks_limits": {"enabled": True}})
    assert engine.evaluate(intent).reason_code == "GREEKS_UNAVAILABLE"


@pytest.mark.parametrize("limit", [float("nan"), float("inf"), None, True])
def test_greeks_limit_invalid_threshold_rejects_opening(tmp_path, limit):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    provider = SimpleNamespace(
        simulated_greeks_after=lambda _: SimpleNamespace(
            net_delta=0.0, net_gamma=0.0, net_theta_ntd=0.0, net_vega_ntd=0.0
        )
    )
    engine = RiskEngine(
        str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0, greeks_provider=provider
    )
    engine.on_config_reload(
        {"global_defaults": {"max_position_lots": 1}, "greeks_limits": {"enabled": True, "net_delta_lots": limit}}
    )
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).reason_code == "GREEKS_UNAVAILABLE"


def test_greeks_limit_uses_one_read_per_snapshot_value(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\ngreeks_limits:\n  enabled: true\n")

    class ChangingSnapshot:
        net_gamma = 0.0
        net_theta_ntd = 0.0
        net_vega_ntd = 0.0
        reads = 0

        @property
        def net_delta(self):
            self.reads += 1
            return 0.0 if self.reads == 1 else float("nan")

    snapshot = ChangingSnapshot()
    engine = RiskEngine(
        str(config),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda *_: 0,
        greeks_provider=SimpleNamespace(simulated_greeks_after=lambda _: snapshot),
    )
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved
    assert snapshot.reads == 1


def test_greeks_unavailable_allows_force_flat(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\ngreeks_limits:\n  enabled: true\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "s", "TXF", IntentType.FORCE_FLAT, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved


def test_greeks_reload_import_failure_blocks_opening(tmp_path, monkeypatch):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    intent = OrderIntent(1, "s", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved
    monkeypatch.setitem(sys.modules, "hft_platform.risk.greeks_limit_validator", None)
    with pytest.raises(ImportError):
        engine.on_config_reload({"global_defaults": {"max_position_lots": 1}, "greeks_limits": {"enabled": True}})
    assert engine.evaluate(intent).reason_code == "RISK_CONFIG_RELOAD_FAILED"
