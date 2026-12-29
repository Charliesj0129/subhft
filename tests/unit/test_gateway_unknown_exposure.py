"""An old reservation is not evidence that an order is terminal."""

import time

import pytest

from hft_platform.contracts.strategy import IntentType
from hft_platform.gateway.exposure import ExposureKey, ExposureStore


def test_unknown_order_reservation_is_released_after_ttl(monkeypatch) -> None:
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    store = ExposureStore(global_max_notional=1_000_000)
    key = ExposureKey("default", "s1", "TX")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="first"
    )[0]
    store._order_ts["first"] = time.monotonic() - 100
    assert store.expire_stale_orders(30) == 1
    assert store.global_notional == 0
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=1_000_000, qty=1, order_key="second"
    ) == (True, "OK")


@pytest.mark.parametrize("intent_type", [IntentType.NEW, IntentType.AMEND])
def test_unconfirmed_order_capacity_blocks_untracked_reservations(intent_type: IntentType) -> None:
    store = ExposureStore(global_max_notional=0)
    store._max_orders = 1
    key = ExposureKey("default", "s1", "TX")
    assert store.check_and_update_typed(key, intent_type=int(IntentType.NEW), price=100, qty=1, order_key="first")[0]
    assert store.check_and_update_typed(
        key, intent_type=int(intent_type), price=100, qty=1, order_key="second", target_order_key="second"
    ) == (False, "ORDER_RESERVATION_CAPACITY")
    assert store.global_notional == 100


def test_duplicate_order_reservation_cannot_overwrite_original() -> None:
    store = ExposureStore(global_max_notional=0)
    key = ExposureKey("default", "s1", "TX")
    args = {"intent_type": int(IntentType.NEW), "price": 100, "qty": 1, "order_key": "first"}
    assert store.check_and_update_typed(key, **args) == (True, "OK")
    assert store.check_and_update_typed(key, **args) == (False, "ORDER_ALREADY_RESERVED")
    assert store.global_notional == 100
    assert store.release_by_order("first") == 100
    assert store.global_notional == 0
