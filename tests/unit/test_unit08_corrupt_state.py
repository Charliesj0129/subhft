from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.hotpath.risk import K_SG_STATE, R_STORM_HALT, check_storm_guard, new_control
from hft_platform.risk.storm_guard import StormGuard


@pytest.mark.parametrize("bad_state", [-1, 4, 99])
def test_corrupt_guard_state_rejects_open_and_preserves_cancel(bad_state: int) -> None:
    guard = StormGuard()
    guard.state = bad_state
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.BUY, 10000, 1)
    assert guard.validate(intent) == (False, "STORMGUARD_INVALID_STATE")
    intent.intent_type = IntentType.CANCEL
    assert guard.validate(intent) == (True, "OK")


@pytest.mark.parametrize("bad_state", [-1, 4, 99])
def test_corrupt_kernel_state_rejects_open_even_if_exempt(bad_state: int) -> None:
    control, _ = new_control(1)
    control[K_SG_STATE] = bad_state
    assert check_storm_guard(control, True, 1000) == R_STORM_HALT


@pytest.mark.parametrize("bad_state", [-1, 4, 99, None])
def test_corrupt_state_still_allows_explicit_halt_and_callback(bad_state: int | None) -> None:
    callback = MagicMock()
    guard = StormGuard(on_halt_callback=callback)
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.BUY, 10000, 1)
    allowed, _, ticket = guard.begin_dispatch(intent)
    assert allowed and ticket is not None
    guard.state = bad_state
    guard.trigger_halt("corrupt state")
    assert guard.state == 3
    assert guard.end_dispatch(ticket)
    callback.assert_called_once_with()
