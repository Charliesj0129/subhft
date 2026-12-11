"""Unconfirmed amendments must not free exposure for another order."""

from hft_platform.contracts.strategy import IntentType
from hft_platform.gateway.exposure import ExposureKey, ExposureStore


def test_decreasing_amend_unconfirmed_keeps_original_reservation() -> None:
    store = ExposureStore(global_max_notional=100)
    key = ExposureKey("default", "s", "TX")
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.NEW), price=100, qty=1, order_key="original"
    ) == (
        True,
        "OK",
    )
    assert store.check_and_update_typed(
        key, intent_type=int(IntentType.AMEND), price=40, qty=1, order_key="amend", target_order_key="original"
    ) == (True, "OK")
    assert store.global_notional == 100
    assert store.check_and_update_typed(key, intent_type=int(IntentType.NEW), price=60, qty=1, order_key="other") == (
        False,
        "GLOBAL_EXPOSURE_LIMIT",
    )
    assert store.release_by_order("original") == 100
