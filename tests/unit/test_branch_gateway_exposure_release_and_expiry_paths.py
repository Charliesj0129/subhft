"""ExposureStore: identity-less AMEND, evicted-bucket release, amend rollback guards, expiry races."""

from __future__ import annotations

import threading
from typing import Callable

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.gateway.exposure import ExposureKey, ExposureStore

PRICE = 170_000_000
NEW = int(IntentType.NEW)
AMEND = int(IntentType.AMEND)


def _key(strategy_id: str = "s1", symbol: str = "TXFA6") -> ExposureKey:
    return ExposureKey("default", strategy_id, symbol)


def _reserve_new(store: ExposureStore, key: ExposureKey, order_key: str, qty: int = 1) -> None:
    assert store.check_and_update_typed(key, intent_type=NEW, price=PRICE, qty=qty, order_key=order_key) == (
        True,
        "OK",
    )


def _amend(
    store: ExposureStore,
    key: ExposureKey,
    target: str,
    reservation_id: object,
    qty: int = 1,
) -> tuple[bool, str]:
    return store.check_and_update_typed(
        key,
        intent_type=AMEND,
        price=PRICE,
        qty=qty,
        order_key=("amend-" + target) if target else "",
        target_order_key=target,
        reservation_id=reservation_id,
    )


def _amend_intent(target: str | None, idempotency_key: str = "") -> OrderIntent:
    return OrderIntent(
        intent_id=9,
        strategy_id="s1",
        symbol="TXFA6",
        intent_type=IntentType.AMEND,
        side=Side.BUY,
        price=PRICE,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=idempotency_key,
        target_order_id=target,
    )


class _HookedLock:
    """Lock proxy that runs queued callbacks right after the lock is released."""

    def __init__(self, inner: threading.Lock, hooks: list[Callable[[], None]]) -> None:
        self._inner = inner
        self._hooks = hooks

    def __enter__(self) -> "_HookedLock":
        self._inner.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._inner.release()
        if self._hooks:
            self._hooks.pop(0)()


def test_amend_without_any_order_identity_leaves_no_blank_tracking_entry():
    """Pins that an identity-less AMEND never creates a tracking entry keyed by the empty string."""
    store = ExposureStore(global_max_notional=PRICE * 5)

    assert _amend(store, _key(), "", None, qty=2) == (True, "OK")

    assert store.get_global_notional() == PRICE * 2
    assert store.has_order("") is False
    assert store.release_by_order("") == 0


def test_amend_without_any_order_identity_still_counts_against_global_limit():
    store = ExposureStore(global_max_notional=PRICE * 3)
    assert _amend(store, _key(), "", None, qty=2) == (True, "OK")

    approved, reason = _amend(store, _key(), "", None, qty=2)

    assert (approved, reason) == (False, "GLOBAL_EXPOSURE_LIMIT")
    assert store.get_global_notional() == PRICE * 2


def test_release_of_amend_without_identity_leaves_other_reservations_untouched():
    """The identity guard in release_exposure is redundant with _rollback_amend, so this pins behaviour only."""
    store = ExposureStore()
    _reserve_new(store, _key(), "orig", qty=2)

    store.release_exposure(_key(), _amend_intent(None))

    assert store.has_order("orig") is True
    assert store.get_exposure("default", "s1", "TXFA6") == PRICE * 2
    assert store.release_by_order("orig") == PRICE * 2


def test_release_typed_of_amend_without_identity_leaves_other_reservations_untouched():
    store = ExposureStore()
    _reserve_new(store, _key(), "orig", qty=2)

    store.release_exposure_typed(_key(), intent_type=AMEND, price=PRICE, qty=1)

    assert store.has_order("orig") is True
    assert store.get_exposure("default", "s1", "TXFA6") == PRICE * 2
    assert store.release_by_order("orig") == PRICE * 2


def test_release_by_order_after_bucket_was_evicted_leaves_other_buckets_intact():
    store = ExposureStore(max_symbols=1)
    key_a = _key("strat_a", "TXFA6")
    key_b = _key("strat_b", "MXFA6")
    _reserve_new(store, key_a, "a1")
    store.release_exposure_typed(key_a, intent_type=NEW, price=PRICE, qty=1)
    assert store.get_global_notional() == 0
    _reserve_new(store, key_b, "b1", qty=3)

    released = store.release_by_order("a1")

    assert released == PRICE
    assert store.get_global_notional() == PRICE * 3
    assert store.get_exposure("default", "strat_b", "MXFA6") == PRICE * 3
    assert store.get_exposure("default", "strat_a", "TXFA6") == 0
    assert store.has_order("a1") is False


def test_bind_order_command_for_unreserved_key_cannot_own_a_later_reservation():
    store = ExposureStore()
    stale_command = object()
    store.bind_order_command("o1", stale_command)
    _reserve_new(store, _key(), "o1")

    assert store.release_by_command("o1", stale_command) == 0

    assert store.has_order("o1") is True
    assert store.get_global_notional() == PRICE


def test_bind_order_command_for_reserved_key_lets_only_that_command_release_it():
    store = ExposureStore()
    owner = object()
    _reserve_new(store, _key(), "o1")
    store.bind_order_command("o1", owner)

    assert store.release_by_command("o1", object()) == 0
    assert store.has_order("o1") is True
    assert store.release_by_command("o1", owner) == PRICE
    assert store.get_global_notional() == 0


def test_bind_amend_command_with_foreign_reservation_id_does_not_arm_rollback():
    store = ExposureStore()
    _reserve_new(store, _key(), "orig")
    reservation = object()
    assert _amend(store, _key(), "orig", reservation, qty=3) == (True, "OK")
    command = object()

    store.bind_amend_command("orig", object(), command)
    store.release_amend_command(_key(), "orig", command)

    assert store.get_exposure("default", "s1", "TXFA6") == PRICE * 3
    assert store.get_global_notional() == PRICE * 3


def test_bind_amend_command_with_matching_reservation_id_rolls_amend_back():
    store = ExposureStore()
    _reserve_new(store, _key(), "orig")
    reservation = object()
    assert _amend(store, _key(), "orig", reservation, qty=3) == (True, "OK")
    command = object()

    store.bind_amend_command("orig", reservation, command)
    store.release_amend_command(_key(), "orig", command)

    assert store.get_exposure("default", "s1", "TXFA6") == PRICE
    assert store.get_global_notional() == PRICE
    assert store.has_order("orig") is True


def test_rollback_of_non_growing_amend_keeps_the_original_reservation():
    store = ExposureStore()
    _reserve_new(store, _key(), "orig", qty=2)
    reservation = object()
    assert _amend(store, _key(), "orig", reservation, qty=1) == (True, "OK")
    assert store.get_global_notional() == PRICE * 2

    store.release_exposure_typed(
        _key(), intent_type=AMEND, price=PRICE, qty=1, target_order_key="orig", reservation_id=reservation
    )

    assert store.has_order("orig") is True
    assert store.get_global_notional() == PRICE * 2
    assert store.release_by_order("orig") == PRICE * 2
    assert store.get_global_notional() == 0


def test_rollback_of_zero_notional_amend_drops_the_placeholder_reservation():
    store = ExposureStore()
    reservation = object()
    assert _amend(store, _key(), "ghost", reservation, qty=0) == (True, "OK")
    assert store.has_order("ghost") is True

    store.release_exposure_typed(
        _key(), intent_type=AMEND, price=PRICE, qty=0, target_order_key="ghost", reservation_id=reservation
    )

    assert store.has_order("ghost") is False
    assert store.get_global_notional() == 0
    assert store.expire_stale_orders(-1.0) == 0


def test_rollback_of_amend_after_bucket_was_evicted_does_not_touch_other_buckets():
    store = ExposureStore(max_symbols=1)
    key_a = _key("strat_a", "TXFA6")
    key_b = _key("strat_b", "MXFA6")
    reservation = object()
    assert _amend(store, key_a, "t1", reservation, qty=1) == (True, "OK")
    store.release_exposure_typed(key_a, intent_type=NEW, price=PRICE, qty=1)
    _reserve_new(store, key_b, "b1", qty=2)

    store.release_exposure_typed(
        key_a, intent_type=AMEND, price=PRICE, qty=1, target_order_key="t1", reservation_id=reservation
    )

    assert store.has_order("t1") is False
    assert store.get_global_notional() == PRICE * 2
    assert store.get_exposure("default", "strat_b", "MXFA6") == PRICE * 2
    assert store.get_exposure("default", "strat_a", "TXFA6") == 0


def test_rollback_of_amend_whose_order_record_vanished_still_reverses_the_delta():
    """White-box: the public API always keeps the order record while an amend is pending."""
    store = ExposureStore()
    key = _key()
    reservation = object()
    assert _amend(store, key, "t1", reservation, qty=2) == (True, "OK")
    store._order_notionals.pop("t1")

    store.release_exposure_typed(
        key, intent_type=AMEND, price=PRICE, qty=2, target_order_key="t1", reservation_id=reservation
    )

    assert store.get_global_notional() == 0
    assert store.get_exposure("default", "s1", "TXFA6") == 0
    assert store.has_order("t1") is False


def test_expire_stale_orders_skips_reservation_refreshed_after_snapshot(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    store = ExposureStore()
    _reserve_new(store, _key(), "o1", qty=2)
    hooks: list[Callable[[], None]] = [lambda: store._order_ts.__setitem__("o1", store._order_ts["o1"] + 10_000.0)]
    store._lock = _HookedLock(store._lock, hooks)

    expired = store.expire_stale_orders(-1.0)

    assert expired == 0
    assert hooks == []
    assert store.has_order("o1") is True
    assert store.get_global_notional() == PRICE * 2


def test_expire_stale_orders_skips_reservation_released_after_snapshot(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    store = ExposureStore()
    _reserve_new(store, _key(), "o1", qty=2)
    _reserve_new(store, _key(), "o2", qty=1)
    hooks: list[Callable[[], None]] = [lambda: store.release_by_order("o1")]
    store._lock = _HookedLock(store._lock, hooks)

    expired = store.expire_stale_orders(-1.0)

    assert hooks == []
    assert expired == 1
    assert store.has_order("o1") is False
    assert store.has_order("o2") is False
    assert store.get_global_notional() == 0


def test_expire_stale_orders_does_not_count_zero_notional_reservation(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")
    store = ExposureStore()
    assert _amend(store, _key(), "ghost", object(), qty=0) == (True, "OK")
    _reserve_new(store, _key(), "real", qty=2)

    expired = store.expire_stale_orders(-1.0)

    assert expired == 1
    assert store.has_order("ghost") is False
    assert store.has_order("real") is False
    assert store.get_global_notional() == 0
