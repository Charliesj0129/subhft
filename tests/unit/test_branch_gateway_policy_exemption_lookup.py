"""GatewayPolicy halt-exempt lookup: predicate preferred, strategy-set fallback, fail-closed default."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, StormGuardState
from hft_platform.gateway.policy import GatewayPolicy, GatewayPolicyMode


@pytest.fixture(autouse=True)
def _no_startup_holdoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")


def _halted_policy(storm_guard: object | None) -> GatewayPolicy:
    policy = GatewayPolicy(storm_guard=storm_guard)
    policy.set_halt()
    return policy


def test_halt_exempt_uses_strategy_set_when_guard_lacks_predicate():
    guard = SimpleNamespace(_halt_exempt_strategies=frozenset({"maker_a"}))
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (True, "HALT_EXEMPT")


def test_halt_blocks_strategy_missing_from_fallback_set():
    guard = SimpleNamespace(_halt_exempt_strategies=frozenset({"maker_a"}))
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_b")

    assert (allowed, reason) == (False, "HALT")


def test_halt_blocks_when_guard_exposes_neither_predicate_nor_set():
    policy = _halted_policy(SimpleNamespace())

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (False, "HALT")


def test_halt_blocks_when_no_storm_guard_is_wired():
    policy = _halted_policy(None)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (False, "HALT")


def test_halt_exempt_predicate_wins_over_stale_strategy_set():
    seen: list[str] = []

    def _predicate(strategy_id: str) -> bool:
        seen.append(strategy_id)
        return False

    guard = SimpleNamespace(is_halt_exempt=_predicate, _halt_exempt_strategies=frozenset({"maker_a"}))
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (False, "HALT")
    assert seen == ["maker_a"]


def test_halt_exempt_predicate_true_admits_strategy():
    guard = SimpleNamespace(is_halt_exempt=lambda strategy_id: strategy_id == "maker_a")
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (True, "HALT_EXEMPT")


def test_non_callable_predicate_attribute_falls_back_to_strategy_set():
    guard = SimpleNamespace(is_halt_exempt=None, _halt_exempt_strategies=frozenset({"maker_a"}))
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (True, "HALT_EXEMPT")


def test_empty_strategy_id_never_consults_exemption_in_halt():
    seen: list[str] = []
    guard = SimpleNamespace(is_halt_exempt=lambda strategy_id: seen.append(strategy_id) or True)
    policy = _halted_policy(guard)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="")

    assert (allowed, reason) == (False, "HALT")
    assert seen == []


def test_degrade_exempt_uses_strategy_set_when_guard_lacks_predicate():
    guard = SimpleNamespace(_halt_exempt_strategies=frozenset({"maker_a"}))
    policy = GatewayPolicy(storm_guard=guard)

    exempt = policy.gate_typed(int(IntentType.NEW), StormGuardState.STORM, strategy_id="maker_a")
    other = policy.gate_typed(int(IntentType.NEW), StormGuardState.STORM, strategy_id="maker_b")

    assert policy.mode == GatewayPolicyMode.DEGRADE
    assert exempt == (True, "DEGRADE_EXEMPT")
    assert other == (False, "DEGRADE")


def test_degrade_blocks_amend_for_strategy_outside_exempt_set():
    guard = SimpleNamespace(_halt_exempt_strategies=frozenset())
    policy = GatewayPolicy(storm_guard=guard)

    allowed, reason = policy.gate_typed(int(IntentType.AMEND), StormGuardState.STORM, strategy_id="maker_a")

    assert (allowed, reason) == (False, "DEGRADE")
