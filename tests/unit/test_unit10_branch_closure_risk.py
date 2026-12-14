"""Unit 10 money-safety branches in risk/engine.py, risk/validators.py and risk/storm_guard.py.

A numpy integer from a position or point-value source is a real integer and
must keep its value; a bool or float must still be refused. A rejection is
fed back to a strategy only once per NEW and only when a sink is wired.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

import hft_platform.risk.engine as engine_module
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.dedup import RefusalReleaseLedger
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import MaxNotionalValidator, PerSymbolNotionalValidator

SYMBOL = "TMFK6"
STRATEGY = "s1"
NOTIONAL_CAP_NTD = 10


def _engine(tmp_path, **kwargs: Any) -> RiskEngine:
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    return RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), **kwargs)


def _intent(intent_id: int = 1, intent_type: IntentType = IntentType.NEW) -> OrderIntent:
    return OrderIntent(intent_id, STRATEGY, SYMBOL, intent_type, Side.BUY, 200_000_000, 1, TIF.LIMIT)


@pytest.mark.parametrize("raw", [np.int64(5), np.int32(5), np.int16(5)])
def test_engine_net_position_keeps_the_value_of_a_numpy_integer_from_a_callable_provider(tmp_path, raw):
    engine = _engine(tmp_path, position_provider=lambda symbol, strategy_id: raw)

    net = engine._current_strategy_symbol_net_position(SYMBOL, STRATEGY)

    assert net == 5
    assert type(net) is int


def test_engine_net_position_sums_numpy_integers_from_a_positions_object_provider(tmp_path):
    held = [
        SimpleNamespace(symbol=SYMBOL, strategy_id=STRATEGY, net_qty=np.int64(3)),
        SimpleNamespace(symbol=SYMBOL, strategy_id=STRATEGY, net_qty=np.int64(-1)),
        SimpleNamespace(symbol=SYMBOL, strategy_id="other", net_qty=np.int64(9)),
    ]
    provider = SimpleNamespace(positions=dict(enumerate(held)))
    engine = _engine(tmp_path, position_provider=provider)

    net = engine._current_strategy_symbol_net_position(SYMBOL, STRATEGY)

    assert net == 2
    assert type(net) is int


@pytest.mark.parametrize("raw", [True, False, 5.0, "5", None, np.bool_(True), np.float64(5.0)])
def test_engine_net_position_refuses_a_provider_value_that_is_not_an_integer(tmp_path, raw):
    engine = _engine(tmp_path, position_provider=lambda symbol, strategy_id: raw)

    with pytest.raises(TypeError, match="position quantity is not an integer"):
        engine._current_strategy_symbol_net_position(SYMBOL, STRATEGY)


def test_engine_fast_path_does_not_exempt_a_new_when_the_position_is_a_bool(tmp_path):
    engine = _engine(tmp_path, position_provider=lambda symbol, strategy_id: True)
    closing = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.SELL, 200_000_000, 1, TIF.LIMIT)

    assert engine._fast_path_exempt(closing) is False


def test_engine_fast_path_exempts_a_new_that_closes_a_numpy_integer_position(tmp_path):
    engine = _engine(tmp_path, position_provider=lambda symbol, strategy_id: np.int64(1))
    closing = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.SELL, 200_000_000, 1, TIF.LIMIT)

    assert engine._fast_path_exempt(closing) is True


def test_first_sight_builds_its_ledger_when_the_engine_has_none_and_refuses_the_repeat(tmp_path):
    engine = _engine(tmp_path)
    engine._seen_new_ledger = None
    intent = _intent()

    assert engine._first_sight(intent) is True
    assert isinstance(engine._seen_new_ledger, RefusalReleaseLedger)
    assert engine._first_sight(intent) is False
    assert engine._first_sight(_intent(intent_id=2)) is True


def test_first_sight_treats_every_non_new_intent_as_first_sight_without_a_ledger(tmp_path):
    engine = _engine(tmp_path)
    engine._seen_new_ledger = None
    cancel = _intent(intent_type=IntentType.CANCEL)

    assert engine._first_sight(cancel) is True
    assert engine._first_sight(cancel) is True
    assert engine._seen_new_ledger is None


def test_may_send_feedback_refuses_when_no_rejection_sink_is_wired(tmp_path, module_log_sink):
    events = module_log_sink(engine_module)
    engine = _engine(tmp_path)

    assert engine._rejection_sink is None
    assert engine._may_send_feedback(_intent(), True, "RISK_REJECT") is False
    assert engine._may_send_feedback(_intent(), False, "RISK_REJECT") is False
    assert [e for e in events if e["event"] == "risk_rejection_of_repeat_not_fed_back"] == []


def test_may_send_feedback_allows_first_sight_and_logs_a_refused_repeat_when_a_sink_is_wired(tmp_path, module_log_sink):
    events = module_log_sink(engine_module)
    engine = _engine(tmp_path, rejection_sink=asyncio.Queue())

    assert engine._may_send_feedback(_intent(), True, "RISK_REJECT") is True
    assert engine._may_send_feedback(_intent(), False, "RISK_REJECT") is False

    repeats = [e for e in events if e["event"] == "risk_rejection_of_repeat_not_fed_back"]
    assert [(e["intent_id"], e["strategy_id"], e["symbol"], e["reason"]) for e in repeats] == [
        (1, STRATEGY, SYMBOL, "RISK_REJECT")
    ]


@pytest.mark.parametrize("validator_type", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize(("price", "allowed"), [(33_333, True), (33_334, False)])
def test_notional_limit_uses_a_numpy_integer_point_value_exactly(validator_type, price, allowed):
    validator = validator_type({"global_defaults": {"max_notional": NOTIONAL_CAP_NTD, "per_symbol_max_notional": 10}})
    validator._multiplier_fn = lambda symbol: np.int64(3)
    intent = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, price, 1, TIF.LIMIT)

    ok, reason = validator.check(intent)

    assert ok is allowed, reason
    if allowed:
        assert reason == "OK"
    else:
        assert "NOTIONAL_EXCEEDED" in reason
        assert "CONTRACT_MULTIPLIER_UNAVAILABLE" not in reason


@pytest.mark.parametrize("validator_type", [MaxNotionalValidator, PerSymbolNotionalValidator])
@pytest.mark.parametrize("multiplier", [np.int64(0), np.int64(-3), np.bool_(True), np.float64(3.0)])
def test_notional_limit_refuses_a_numpy_point_value_that_is_not_a_positive_integer(validator_type, multiplier):
    validator = validator_type({"global_defaults": {"max_notional": NOTIONAL_CAP_NTD, "per_symbol_max_notional": 10}})
    validator._multiplier_fn = lambda symbol: multiplier
    intent = OrderIntent(1, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, 1, 1, TIF.LIMIT)

    assert validator.check(intent) == (False, "CONTRACT_MULTIPLIER_UNAVAILABLE")


def test_storm_guard_has_no_state_below_warm_other_than_normal():
    """De-escalation always starts above NORMAL, so a cooldown applies to every case.

    ``StormGuard.update`` picks the HALT, STORM or WARM cooldown when the target
    state is below the current one. Its final ``else`` (no cooldown) needs a
    current state below WARM and a lower target, which cannot exist while NORMAL
    is the minimum. A new lowest state makes this test fail so that branch gets a
    behavioural test instead of a silent zero-second cooldown.
    """
    below_warm = [state for state in StormGuardState if state < StormGuardState.WARM]

    assert below_warm == [StormGuardState.NORMAL]
    assert min(StormGuardState) is StormGuardState.NORMAL
    assert [state for state in StormGuardState if state > min(StormGuardState)] == [
        StormGuardState.WARM,
        StormGuardState.STORM,
        StormGuardState.HALT,
    ]
