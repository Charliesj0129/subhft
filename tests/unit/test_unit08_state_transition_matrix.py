"""All state-to-state endpoints through the production StormGuard entrypoints."""

from __future__ import annotations

import pytest

from hft_platform.contracts.strategy import StormGuardState
from hft_platform.risk.storm_guard import StormGuard

_STATES = (StormGuardState.NORMAL, StormGuardState.WARM, StormGuardState.STORM, StormGuardState.HALT)


def test_state_transition_matrix_lists_all_states() -> None:
    assert set(StormGuardState) == set(_STATES)


@pytest.mark.parametrize("initial", _STATES, ids=lambda state: state.name)
@pytest.mark.parametrize("target", _STATES, ids=lambda state: state.name)
def test_state_transition_reaches_requested_endpoint(initial: StormGuardState, target: StormGuardState) -> None:
    guard = StormGuard()
    guard.state = initial
    guard._warm_cooldown_s = 0
    guard._storm_cooldown_s = 0
    guard._halt_cooldown_s = 0
    guard._de_escalate_threshold = 1

    if target == StormGuardState.HALT:
        guard.trigger_halt("matrix")
    else:
        latency = {StormGuardState.NORMAL: 0, StormGuardState.WARM: 5_000, StormGuardState.STORM: 20_000}[target]
        guard.update(latency_us=latency)
    assert guard.state == target
