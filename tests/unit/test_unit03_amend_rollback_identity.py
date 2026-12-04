"""A rejected amend may release only its own reservation delta."""

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.gateway.exposure import ExposureKey, ExposureStore


@pytest.mark.parametrize("typed", [False, True])
def test_stale_amend_rejection_keeps_later_unknown_order_exposure(typed: bool) -> None:
    store = ExposureStore(global_max_notional=300)
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(key, intent_type=IntentType.NEW, price=100, qty=1, order_key="original") == (
        True,
        "OK",
    )

    def amend(order_key: str, price: int) -> OrderIntent:
        return OrderIntent(
            intent_id=1,
            strategy_id="s",
            symbol="TX",
            intent_type=IntentType.AMEND,
            side=Side.BUY,
            price=price,
            qty=1,
            idempotency_key=order_key,
            target_order_id="original",
        )

    first, second = amend("amend-1", 200), amend("amend-2", 300)
    for intent in (first, second):
        assert store.check_and_update(key, intent, order_key=intent.idempotency_key) == (True, "OK")

    if typed:
        store.release_exposure_typed(
            key, intent_type=IntentType.AMEND, price=200, qty=1, order_key="amend-1", target_order_key="original"
        )
    else:
        store.release_exposure(key, first, order_key="amend-1")

    assert store.global_notional == 300
    assert store.check_and_update_typed(key, intent_type=IntentType.NEW, price=100, qty=1, order_key="other") == (
        False,
        "GLOBAL_EXPOSURE_LIMIT",
    )


def test_amend_rejection_requires_matching_identity_and_bucket() -> None:
    store = ExposureStore(global_max_notional=300)
    key = ExposureKey("default", "s", "TX")
    other_key = ExposureKey("default", "s", "MTX")
    assert store.check_and_update_typed(key, intent_type=IntentType.NEW, price=100, qty=1, order_key="original")[0]
    amend = dict(intent_type=IntentType.AMEND, price=200, qty=1, order_key="amend", target_order_key="original")
    assert store.check_and_update_typed(key, **amend) == (True, "OK")

    store.release_exposure_typed(other_key, **amend)
    store.release_exposure_typed(key, **{**amend, "order_key": ""})
    assert store.global_notional == 200
    store.release_exposure_typed(key, **amend)
    store.release_exposure_typed(key, **amend)
    assert store.global_notional == 100
    assert store.release_by_order("original") == 100


def test_tracked_amend_at_capacity_keeps_slot_and_enforces_limit() -> None:
    store = ExposureStore(global_max_notional=300)
    store._max_orders = 1
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(key, intent_type=IntentType.NEW, price=100, qty=1, order_key="original")[0]
    assert store.check_and_update_typed(
        key, intent_type=IntentType.AMEND, price=200, qty=1, order_key="amend", target_order_key="original"
    ) == (True, "OK")
    assert store.check_and_update_typed(
        key, intent_type=IntentType.AMEND, price=400, qty=1, order_key="another", target_order_key="original"
    ) == (False, "GLOBAL_EXPOSURE_LIMIT")
    assert store.global_notional == 200
