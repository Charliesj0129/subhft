"""A failed risk reload must not admit orders with partially updated limits."""

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import RiskValidator


def test_risk_reload_failure_blocks_opening_until_successful_reload(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    order = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    cancel = OrderIntent(2, "strategy", "TXF", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    assert engine.evaluate(order).approved

    config.write_text("global_defaults:\n  max_position_lots: invalid\n")
    engine.reload_config()
    decision = engine.evaluate(order)
    assert not decision.approved
    assert decision.reason_code == "RISK_CONFIG_RELOAD_FAILED"
    assert engine.evaluate(cancel).approved

    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine.reload_config()
    assert engine.evaluate(order).approved


def test_config_callback_failure_blocks_opening_until_complete_reload(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    order = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)

    with pytest.raises(ValueError):
        engine.on_config_reload({"global_defaults": {"max_position_lots": "invalid"}})
    assert engine.evaluate(order).reason_code == "RISK_CONFIG_RELOAD_FAILED"
    engine.on_config_reload({"global_defaults": {"max_position_lots": 1}})
    assert engine.evaluate(order).approved


@pytest.mark.parametrize("callback", [False, True])
def test_stormguard_reload_failure_keeps_risk_blocked(tmp_path, callback):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    engine.storm_guard = MagicMock()
    engine.storm_guard.reload_thresholds.side_effect = ValueError("invalid threshold")
    order = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)

    if callback:
        with pytest.raises(ValueError):
            engine.on_config_reload({"global_defaults": {"max_position_lots": 1}})
    else:
        engine.reload_config()
    assert engine.evaluate(order).reason_code == "RISK_CONFIG_RELOAD_FAILED"


def test_risk_rejects_order_when_config_changes_during_evaluation(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 2\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    entered, resume = threading.Event(), threading.Event()

    class PausedValidator(RiskValidator):
        def check(self, intent):
            entered.set()
            assert resume.wait(timeout=5)
            return True, "OK"

    engine.validators.append(PausedValidator(engine.config))
    order = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 2, TIF.LIMIT)
    decisions = []
    worker = threading.Thread(target=lambda: decisions.append(engine.evaluate(order)))
    worker.start()
    try:
        assert entered.wait(timeout=5)
        engine.on_config_reload({"global_defaults": {"max_position_lots": 1}})
    finally:
        resume.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    assert len(decisions) == 1
    assert not decisions[0].approved
    assert decisions[0].reason_code == "RISK_CONFIG_CHANGED"


def test_config_reload_callback_rejects_overlapping_reload(tmp_path):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    assert engine._config_reload_lock.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            engine.on_config_reload({"global_defaults": {"max_position_lots": 2}})
    finally:
        engine._config_reload_lock.release()
    assert engine.config["global_defaults"]["max_position_lots"] == 1


@pytest.mark.parametrize("callback", [False, True])
def test_overlapping_reload_keeps_opening_orders_blocked_until_retry(tmp_path, monkeypatch, callback):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 2\n")
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    entered, resume = threading.Event(), threading.Event()
    original = RiskEngine._apply_config_reload

    def paused_apply(self, new_config):
        entered.set()
        assert resume.wait(timeout=5)
        original(self, new_config)

    monkeypatch.setattr(RiskEngine, "_apply_config_reload", paused_apply)
    worker = threading.Thread(target=engine.reload_config)
    worker.start()
    try:
        assert entered.wait(timeout=5)
        config.write_text("global_defaults:\n  max_position_lots: 1\n")
        if callback:
            with pytest.raises(RuntimeError, match="already running"):
                engine.on_config_reload({"global_defaults": {"max_position_lots": 1}})
        else:
            engine.reload_config()
    finally:
        resume.set()
        worker.join(timeout=5)
    assert not worker.is_alive()
    order = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 2, TIF.LIMIT)
    cancel = OrderIntent(2, "strategy", "TXF", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    assert engine.evaluate(order).reason_code == "RISK_CONFIG_RELOAD_FAILED"
    assert engine.evaluate(cancel).approved
    monkeypatch.setattr(RiskEngine, "_apply_config_reload", original)
    engine.reload_config()
    assert engine.evaluate(order).reason_code.startswith("POSITION_LIMIT_EXCEEDED")
