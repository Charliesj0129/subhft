from __future__ import annotations

import numpy as np
import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.risk.storm_guard import StormGuard


@pytest.mark.parametrize("qty", [1.5, "1", None, True])
@pytest.mark.parametrize("halt", [True, False])
def test_reduce_only_rejects_nonintegral_quantity(qty: object, halt: bool) -> None:
    guard = StormGuard(position_provider=lambda _symbol, _strategy: 1)
    if halt:
        guard.trigger_halt("test")
    else:
        guard.trigger_storm("test")
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.SELL, 10000, 1)
    intent.qty = qty
    assert guard.validate(intent) == (False, "STORMGUARD_HALT" if halt else "STORMGUARD_STORM_BLOCKED")


@pytest.mark.parametrize("qty", [1, np.int64(1)])
def test_halt_reduce_only_accepts_integer_quantity(qty: int) -> None:
    guard = StormGuard(position_provider=lambda _symbol, _strategy: 1)
    guard.trigger_halt("test")
    intent = OrderIntent(1, "s", "X", IntentType.NEW, Side.SELL, 10000, qty)
    assert guard.validate(intent) == (True, "HALT_REDUCE_ONLY")
