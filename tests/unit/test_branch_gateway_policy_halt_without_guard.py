"""GatewayPolicy blocks a new order under HALT whatever guard it was given."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, StormGuardState
from hft_platform.gateway.policy import GatewayPolicy


@pytest.fixture(autouse=True)
def _no_startup_holdoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")


def _halted_policy(storm_guard: object | None) -> GatewayPolicy:
    policy = GatewayPolicy(storm_guard=storm_guard)
    policy.set_halt()
    return policy


def test_halt_blocks_with_a_bare_guard():
    policy = _halted_policy(SimpleNamespace())

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (False, "HALT")


def test_halt_blocks_when_no_storm_guard_is_wired():
    policy = _halted_policy(None)

    allowed, reason = policy.gate_typed(int(IntentType.NEW), StormGuardState.HALT, strategy_id="maker_a")

    assert (allowed, reason) == (False, "HALT")
