"""An untracked original reserves the full amended notional."""

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.gateway.exposure import ExposureKey, ExposureStore


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("target", ["", "missing-original"])
def test_amend_without_original_reservation_reserves_full_notional(typed, target):
    store = ExposureStore(global_max_notional=100)
    key = ExposureKey("default", "s", "TX")
    if typed:
        result = store.check_and_update_typed(
            key, intent_type=IntentType.AMEND, price=10, qty=1, order_key="amend", target_order_key=target
        )
    else:
        intent = OrderIntent(
            intent_id=2,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.AMEND,
            side=Side.BUY,
            price=10,
            qty=1,
            idempotency_key="amend",
            target_order_id=target,
        )
        result = store.check_and_update(key, intent, order_key="amend")
    assert result == (True, "OK")
    assert store.global_notional == 10
    assert store.has_order(target or "amend")


def test_zero_notional_untracked_amend_rollback_reclaims_slot():
    store = ExposureStore()
    key = ExposureKey("default", "s", "TX")
    args = dict(intent_type=IntentType.AMEND, price=10, qty=0, order_key="amend", target_order_key="missing")
    assert store.check_and_update_typed(key, **args) == (True, "OK")
    store.release_exposure_typed(key, **args)
    assert store.global_notional == 0
    assert not store.has_order("missing")
