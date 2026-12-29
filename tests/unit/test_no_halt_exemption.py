"""No strategy trades through HALT or STORM, and none may pass for the platform's own exit."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.contracts.constants import (
    FLATTENER_STRATEGY_ID,
    PLATFORM_EXIT_INTENT_ID_BASE,
    is_platform_exit_identity,
)
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.strategy.base import BaseStrategy
from hft_platform.strategy.runner import StrategyRunner

RETIRED = "HFT_STORMGUARD_HALT_EXEMPT_STRATEGIES"
SYMBOL = "TMFL6"
FLAT = OrderIntent(1, "S1", SYMBOL, IntentType.FORCE_FLAT, Side.SELL, 0, 1, TIF.IOC)


def _typed(intent: OrderIntent) -> tuple:
    head = (intent.intent_id, intent.strategy_id, intent.symbol, 0, 1, 0, 1, 0, "", 0, 0, intent.reason)
    return ("typed_intent_v1", *head, "", "", 0, 0, "LMT")


@pytest.mark.parametrize("state", [StormGuardState.HALT, StormGuardState.STORM])
def test_a_strategy_named_in_the_retired_setting_is_held_like_any_other(monkeypatch, state) -> None:
    monkeypatch.setenv(RETIRED, "S1")
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    with capture_logs() as logs:
        guard = StormGuard()
    assert [entry["event"] for entry in logs if entry["log_level"] == "error"] == ["halt_exempt_strategies_ignored"]
    guard.state = state
    opening = replace(FLAT, intent_type=IntentType.NEW)
    assert guard.validate(opening)[0] is False
    policy = GatewayPolicy(storm_guard=guard)
    if state == StormGuardState.HALT:
        policy.set_halt()
    assert policy.gate(opening, state)[0] is False


@pytest.mark.parametrize("value", [None, "", " "])
def test_an_unset_retired_setting_is_not_reported(monkeypatch, value) -> None:
    monkeypatch.delenv(RETIRED, raising=False)
    if value is not None:
        monkeypatch.setenv(RETIRED, value)
    with capture_logs() as logs:
        StormGuard()
    assert not [entry for entry in logs if entry["event"] == "halt_exempt_strategies_ignored"]


@pytest.mark.parametrize(
    ("strategy", "number", "reason", "platform"),
    [
        (FLATTENER_STRATEGY_ID, 1, "", True),
        ("S1", PLATFORM_EXIT_INTENT_ID_BASE, "loss_exit:kill_switch", True),
        ("S1", PLATFORM_EXIT_INTENT_ID_BASE - 1, "loss_exit:kill_switch", False),
        ("S1", PLATFORM_EXIT_INTENT_ID_BASE, "stop", False),
    ],
)
def test_the_identity_of_a_platform_exit(strategy: str, number: int, reason: str, platform: bool) -> None:
    assert is_platform_exit_identity(strategy, number, reason) is platform


class _Strategy(BaseStrategy):
    def __init__(self, emits: list[Any]) -> None:
        super().__init__("S1", symbols=[SYMBOL])
        self.emits = emits
        self.feedback: list[Any] = []

    def handle_event(self, ctx: Any, event: Any) -> list[Any]:
        return self.emits

    def on_session_end(self, ctx: Any) -> list[Any]:
        return self.emits

    def on_risk_feedback(self, feedback: Any) -> None:
        self.feedback.append(feedback)


def _runner(strategy: _Strategy) -> tuple[StrategyRunner, list[Any]]:
    sent: list[Any] = []
    queue = SimpleNamespace(put_nowait=sent.append, submit_nowait=sent.append, submit_typed_nowait=sent.append)
    runner = StrategyRunner(MagicMock(), queue)
    runner.strategies.clear()
    runner.register(strategy)
    return runner, sent


def _drive(runner: StrategyRunner, at_session_end: bool) -> None:
    if at_session_end:
        runner.track_gate = SimpleNamespace(symbol_to_track={SYMBOL: {"night"}})
        asyncio.run(runner.dispatch_session_end_force_flat("night"))
    else:
        asyncio.run(runner.process_event(SimpleNamespace(symbol=SYMBOL, meta=None)))


CLAIMS = [
    ({"strategy_id": FLATTENER_STRATEGY_ID}, "PLATFORM_EXIT_IDENTITY"),
    ({"reason": "loss_exit:kill_switch"}, "PLATFORM_EXIT_IDENTITY"),
    ({"intent_id": PLATFORM_EXIT_INTENT_ID_BASE}, "PLATFORM_EXIT_IDENTITY"),
    ({"strategy_id": "S2"}, "FOREIGN_STRATEGY_ID"),
]


@pytest.mark.parametrize(("claim", "reason"), CLAIMS)
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("at_session_end", [False, True])
def test_a_strategy_sends_only_as_itself(claim, reason: str, typed: bool, at_session_end: bool) -> None:
    forged = replace(FLAT, **claim)
    honest = replace(FLAT, intent_id=2)
    emits = [_typed(forged), _typed(honest)] if typed else [forged, honest]
    strategy = _Strategy(emits)
    runner, sent = _runner(strategy)
    _drive(runner, at_session_end)
    assert [intent[1] if typed else intent.intent_id for intent in sent] == [2]
    [refusal] = strategy.feedback
    assert (refusal.reason_code, refusal.strategy_id, refusal.was_approved) == (reason, "S1", False)
    assert refusal.intent_id == forged.intent_id


@pytest.mark.parametrize("at_session_end", [False, True])
def test_a_strategy_that_fails_on_its_refusal_does_not_stop_the_orders_after_it(at_session_end: bool) -> None:
    strategy = _Strategy([replace(FLAT, reason="loss_exit:x"), replace(FLAT, intent_id=2)])
    strategy.on_risk_feedback = MagicMock(side_effect=RuntimeError("strategy bug"))
    runner, sent = _runner(strategy)
    _drive(runner, at_session_end)
    strategy.on_risk_feedback.assert_called_once()
    assert [intent.intent_id for intent in sent] == [2]


def test_an_intent_id_that_only_looks_numeric_does_not_break_the_check() -> None:
    odd = replace(FLAT)
    odd.intent_id = chr(0xB2)
    runner, sent = _runner(_Strategy([odd]))
    _drive(runner, False)
    assert sent == [odd]
