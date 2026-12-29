"""RiskEngine: a reload is announced and never waited for, and a position lookup never blocks."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import DailyLossLimitValidator


class _Busy:
    """A lock another thread holds: taking it must not wait."""

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        assert not blocking, "would wait for the other thread"
        return False


@pytest.fixture
def engine(tmp_path) -> RiskEngine:
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 5\n", encoding="utf-8")
    return RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)


def test_a_reload_is_announced_when_it_starts_and_when_it_completes(engine) -> None:
    seen: list[bool] = []
    engine.add_config_state_sink(seen.append)
    generation = engine._begin_config_reload()
    assert seen == [False, True]
    assert engine._finish_config_reload(generation) is True
    assert seen == [False, True, False]
    engine._config_reload_lock.release()


def test_a_second_reload_is_refused_at_once(engine) -> None:
    engine._config_reload_lock = _Busy()
    assert engine._begin_config_reload() is None
    assert engine._config_reload_failed is True


def test_a_position_book_in_use_is_unavailable_at_once(engine) -> None:
    engine._position_provider = SimpleNamespace(_recovery_positions={}, _fill_lock=_Busy(), positions={})
    with pytest.raises(RuntimeError, match="snapshot unavailable"):
        engine._current_strategy_symbol_net_position("TMFR1", "S")


def test_numpy_integers_are_accepted_as_order_fields(engine) -> None:
    intent = OrderIntent(
        intent_id=1,
        strategy_id="S",
        symbol="TXF",
        intent_type=np.int64(IntentType.NEW),
        side=np.int64(Side.BUY),
        price=10_000,
        qty=np.int64(1),
    )
    decision = engine.evaluate(intent)
    assert decision.approved, decision.reason_code


def test_under_halt_a_close_already_spoken_for_is_refused(engine) -> None:
    engine._position_provider = lambda *_: 2
    engine._pending_provider = lambda *_: (0, 2)
    engine.storm_guard.set_position_provider(lambda *_: 2)
    engine.storm_guard.trigger_halt("test")
    decision = engine.evaluate(OrderIntent(1, "S", "TXF", IntentType.NEW, Side.SELL, 10_000, 1))
    assert (decision.approved, decision.reason_code) == (False, "STORMGUARD_REDUCE_UNVERIFIED")


def _latch_daily_loss(engine: RiskEngine) -> None:
    latched = [item for item in engine.validators if isinstance(item, DailyLossLimitValidator)]
    assert len(latched) == 1
    latched[0].halt_triggered = True


def test_an_approved_cancel_still_carries_a_latched_daily_loss_to_the_guard(engine) -> None:
    _latch_daily_loss(engine)
    assert engine.evaluate(OrderIntent(1, "S", "TXF", IntentType.CANCEL, Side.BUY, 0, 0)).approved
    assert engine.storm_guard.state == StormGuardState.HALT


def test_a_guard_that_does_not_report_its_hold_is_told_of_the_latch(engine) -> None:
    _latch_daily_loss(engine)
    engine.storm_guard = SimpleNamespace(set_daily_loss_hold=MagicMock())
    engine._sync_daily_loss_hold()
    engine.storm_guard.set_daily_loss_hold.assert_called_once_with(True)


@pytest.mark.parametrize("may_send", [True, False])
@pytest.mark.parametrize("wired", [True, False])
def test_a_refused_admission_is_fed_back_once_when_it_may_be(engine, monkeypatch, wired, may_send) -> None:
    monkeypatch.setattr(RiskEngine, "_may_send_feedback", lambda *_: may_send)
    engine._rejection_sink = sink = asyncio.Queue() if wired else None
    engine._admission = SimpleNamespace(admit=lambda _cmd: (False, "PENDING_LIMIT"))
    anonymous = SimpleNamespace(strategy_id="S", symbol="TXF", side=Side.BUY)
    command = OrderCommand(1, anonymous, 2**62, StormGuardState.NORMAL)
    assert engine._admit_command(command, anonymous, True) is False
    if wired:
        assert sink.qsize() == int(may_send)
    if wired and may_send:
        feedback = sink.get_nowait()
        assert (feedback.intent_id, feedback.reason_code) == (0, "PENDING_LIMIT")
