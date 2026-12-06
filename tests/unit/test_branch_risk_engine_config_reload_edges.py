"""RiskEngine config reload: guards without reload hooks, legacy validators, superseded reloads.

A reload that is superseded by a newer one must leave the engine fail-closed
(new orders rejected) until a reload completes, and a validator without its own
``reload`` must still lose its stale caches and adopt the new limits.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.risk import engine as engine_module
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.risk.validators import PriceBandValidator

SCALE = 10_000
CONFIG = """
global_defaults:
  max_price_cap: 5000.0
  tick_size: 0.01
  price_band_ticks: 20
risk:
  max_order_size: 100
  max_position: 200
  max_notional: 10000000
"""
RAISED_CAP_CONFIG = CONFIG.replace("max_price_cap: 5000.0", "max_price_cap: 9000.0")


class _BareGuard:
    state = StormGuardState.NORMAL

    def set_position_provider(self, provider):
        self.provider = provider

    def validate(self, intent):
        return True, "OK"

    def is_halt_exempt(self, strategy_id):
        return False


class _LegacyValidator:
    reload = None

    def __init__(self):
        self.config = {"old": True}
        self.defaults = {"old": 1}
        self.strat_configs = {"old_strategy": {}}
        self._price_cache = {"TMFK6": 1}
        self._tick_cache = [1, 2]
        self._plain = {"keep": 1}

    def check(self, intent):
        return True, "OK"


def _engine(tmp_path, *, storm_guard=None, text=CONFIG) -> tuple[RiskEngine, str]:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(text, encoding="utf-8")
    engine = RiskEngine(
        str(cfg), asyncio.Queue(), asyncio.Queue(), storm_guard=storm_guard, position_provider=lambda *_: 0
    )
    return engine, str(cfg)


def _new_order(price: int = 100 * SCALE) -> OrderIntent:
    return OrderIntent(
        intent_id=1, strategy_id="s1", symbol="2330", intent_type=IntentType.NEW, side=Side.BUY, price=price, qty=1
    )


def _price_band(engine: RiskEngine) -> PriceBandValidator:
    return next(v for v in engine.validators if isinstance(v, PriceBandValidator))


def _warnings(spy) -> list[str]:
    return [call.args[0] for call in spy.warning.call_args_list if call.args]


def test_engine_boots_with_a_guard_that_has_no_threshold_reload_hooks(tmp_path):
    guard = _BareGuard()

    engine, _ = _engine(tmp_path, storm_guard=guard)

    assert engine.storm_guard is guard
    assert guard.provider == engine._current_strategy_symbol_net_position


def test_sighup_reload_succeeds_when_the_guard_has_no_threshold_reload_hook(tmp_path):
    engine, path = _engine(tmp_path, storm_guard=_BareGuard())
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(RAISED_CAP_CONFIG)

    engine.reload_config()

    assert engine._config_reload_failed is False
    assert _price_band(engine)._max_price_cap_raw == 9000.0


def test_watcher_reload_succeeds_when_the_guard_has_no_threshold_reload_hook(tmp_path):
    engine, _ = _engine(tmp_path, storm_guard=_BareGuard())
    new_config = {"global_defaults": {"max_price_cap": 9000.0}, "strategies": {}}

    engine.on_config_reload(new_config)

    assert engine._config_reload_failed is False
    assert _price_band(engine)._max_price_cap_raw == 9000.0
    assert engine.config == new_config


def test_superseded_watcher_reload_leaves_new_orders_rejected_until_a_reload_completes(tmp_path, monkeypatch):
    engine, _ = _engine(tmp_path)
    spy = MagicMock()
    monkeypatch.setattr(engine_module, "logger", spy)

    def newer_reload_arrives(self, config):
        engine._config_generation += 1

    monkeypatch.setattr(StormGuard, "reload_thresholds", newer_reload_arrives)

    engine.on_config_reload({"global_defaults": {"max_price_cap": 9000.0}, "strategies": {}})

    assert engine._config_reload_failed is True
    assert "risk_config_reload_superseded_retry_required" in _warnings(spy)
    assert engine.evaluate(_new_order()).reason_code == "RISK_CONFIG_RELOAD_FAILED"
    cancel = OrderIntent(
        intent_id=2, strategy_id="s1", symbol="2330", intent_type=IntentType.CANCEL, side=Side.BUY, price=0, qty=0
    )
    assert engine.evaluate(cancel).approved is True


def test_a_completed_reload_after_a_superseded_one_clears_the_failed_latch(tmp_path, monkeypatch):
    engine, _ = _engine(tmp_path)
    original = StormGuard.reload_thresholds
    monkeypatch.setattr(StormGuard, "reload_thresholds", lambda self, config: setattr(engine, "_config_generation", 99))
    engine.on_config_reload({"global_defaults": {}, "strategies": {}})
    assert engine._config_reload_failed is True

    monkeypatch.setattr(StormGuard, "reload_thresholds", original)
    engine.on_config_reload({"global_defaults": {}, "strategies": {}})

    assert engine._config_reload_failed is False
    assert engine.evaluate(_new_order()).approved is True


def test_watcher_reload_while_another_reload_runs_raises_and_stays_fail_closed(tmp_path):
    engine, _ = _engine(tmp_path)
    assert engine._config_reload_lock.acquire(blocking=False)
    try:
        with pytest.raises(RuntimeError, match="already running"):
            engine.on_config_reload({"global_defaults": {}, "strategies": {}})
        assert engine._config_reload_failed is True
    finally:
        engine._config_reload_lock.release()


def test_validator_without_a_reload_hook_loses_dict_caches_and_adopts_new_limits(tmp_path):
    engine, _ = _engine(tmp_path, storm_guard=_BareGuard())
    legacy = _LegacyValidator()
    engine.validators = [legacy]
    new_config = {"global_defaults": {"max_price_cap": 9.0}, "strategies": {"alpha": {"max_notional": 1}}}

    engine.on_config_reload(new_config)

    assert legacy._price_cache == {}
    assert legacy._tick_cache == [1, 2]
    assert legacy._plain == {"keep": 1}
    assert legacy.config == new_config
    assert legacy.defaults == {"max_price_cap": 9.0}
    assert legacy.strat_configs == {"alpha": {"max_notional": 1}}
