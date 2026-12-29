"""Exposure store: the limits hold to the last unit, and a released order leaves nothing behind."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
from hft_platform.gateway import exposure as exposure_module
from hft_platform.gateway.exposure import ExposureKey, ExposureLimits, ExposureStore, order_key_for

KEY = ExposureKey("acct", "S", "TMFR1")
PER_ORDER_MAPS = (
    "_order_notionals",
    "_order_ts",
    "_order_exp_keys",
    "_order_commands",
    "_pending_amend_deltas",
    "_pending_amend_keys",
    "_pending_amend_commands",
)


def _store(global_max: int = 0, strategy_max: int = 0, max_symbols: int = 100) -> ExposureStore:
    return ExposureStore(global_max, {"S": ExposureLimits(strategy_max)}, max_symbols)


def _reserve(store: ExposureStore, kind: IntentType, order: str, qty: int, **fields) -> tuple[bool, str]:
    fields = {"key": KEY, "price": 1, "target_order_key": order, "order_key": order, **fields}
    return store.check_and_update_typed(intent_type=kind, qty=qty, **fields)


def _roll_back(store: ExposureStore, order: str) -> None:
    store.release_exposure_typed(
        KEY, intent_type=IntentType.AMEND, price=1, qty=1, order_key=order, target_order_key=order
    )


def test_an_order_without_an_intent_id_is_named_zero() -> None:
    assert order_key_for(SimpleNamespace(strategy_id="S")) == "S:0"


@pytest.mark.parametrize("kind", [IntentType.NEW, IntentType.AMEND])
@pytest.mark.parametrize("limits", [(10, 0), (0, 10), (1, 0), (0, 1)])
def test_a_limit_admits_exactly_its_own_value(kind, limits) -> None:
    limit = max(limits)
    store = _store(*limits)
    assert _reserve(store, kind, "over", limit + 1)[0] is False
    assert _reserve(store, kind, "at", limit) == (True, "OK")
    assert _reserve(store, kind, "next", 1)[0] is False


@pytest.mark.parametrize("limits", [(10, 0), (0, 10)])
def test_growing_an_order_by_one_unit_is_still_checked(limits) -> None:
    store = _store(*limits)
    assert _reserve(store, IntentType.NEW, "a", 10)[0]
    assert _reserve(store, IntentType.AMEND, "a", 11)[0] is False
    assert store.global_notional == 10


@pytest.mark.parametrize("kind", [IntentType.NEW, IntentType.AMEND])
def test_a_zero_limit_means_no_limit(kind) -> None:
    assert _reserve(_store(), kind, "a", 1_000_000) == (True, "OK")


def test_the_strategy_total_adds_orders_and_forgets_released_ones() -> None:
    store = _store(strategy_max=10)
    assert _reserve(store, IntentType.NEW, "a", 5)[0]
    assert _reserve(store, IntentType.NEW, "b", 5)[0]
    store.release_by_order("a")
    store.release_by_order("b")
    assert _reserve(store, IntentType.NEW, "c", 10) == (True, "OK")


def test_an_empty_bucket_left_by_an_amend_can_be_evicted() -> None:
    store = _store(max_symbols=1)
    assert _reserve(store, IntentType.AMEND, "a", 0)[0]
    assert _reserve(store, IntentType.NEW, "b", 1, key=ExposureKey("acct", "S", "TXFR1")) == (True, "OK")


def test_an_unpriced_order_is_named_as_such() -> None:
    assert _reserve(_store(), IntentType.NEW, "a", 1, price=0) == (False, "EXPOSURE_UNPRICED_ORDER")


def test_only_market_price_types_are_unbounded() -> None:
    assert _reserve(_store(), IntentType.NEW, "a", 1, price_type="lmt") == (True, "OK")
    assert _reserve(_store(), IntentType.NEW, "a", 1, price_type="mkt") == (False, "EXPOSURE_UNBOUNDED_MARKET_NEW")


@pytest.mark.parametrize("kind", [IntentType.NEW, IntentType.AMEND])
def test_a_key_is_never_both_reserved_and_released(kind) -> None:
    store = _store()
    assert _reserve(store, IntentType.NEW, "a", 1)[0]
    assert store.release_by_order("a") == 1
    assert store.global_notional == 0
    assert "a" in store._released_orders
    assert _reserve(store, kind, "a", 1)[0]
    assert "a" not in store._released_orders


def test_a_released_order_leaves_no_record() -> None:
    store = _store()
    _reserve(store, IntentType.NEW, "a", 5)
    store.bind_order_command("a", object())
    reservation = object()
    _reserve(store, IntentType.AMEND, "a", 6, reservation_id=reservation)
    store.bind_amend_command("a", reservation, object())
    assert all("a" in getattr(store, name) for name in PER_ORDER_MAPS)
    store.release_by_order("a")
    assert not any(getattr(store, name) for name in PER_ORDER_MAPS)


def test_a_rolled_back_amend_leaves_only_the_original_order() -> None:
    store = _store()
    _reserve(store, IntentType.NEW, "a", 5)
    reservation, command = object(), object()
    _reserve(store, IntentType.AMEND, "a", 6, reservation_id=reservation)
    store.bind_amend_command("a", reservation, command)
    store.release_amend_command(KEY, "a", command)
    assert store.global_notional == 5
    assert not store._pending_amend_keys
    assert not store._pending_amend_commands


def test_rolling_back_an_amend_takes_nothing_from_other_orders() -> None:
    store = _store()
    _reserve(store, IntentType.NEW, "other", 5)
    _reserve(store, IntentType.AMEND, "untracked", 3)
    _roll_back(store, "untracked")
    assert store.get_exposure("acct", "S", "TMFR1") == 5
    assert not store.has_order("untracked")


def test_the_command_of_a_superseded_amend_cannot_undo_the_next_one() -> None:
    store = _store()
    _reserve(store, IntentType.NEW, "a", 5)
    first, superseded = object(), object()
    _reserve(store, IntentType.AMEND, "a", 6, reservation_id=first)
    store.bind_amend_command("a", first, superseded)
    _reserve(store, IntentType.AMEND, "a", 8, reservation_id=object())
    store.release_amend_command(KEY, "a", superseded)
    assert store.global_notional == 8


def test_expiry_releases_only_past_the_age_and_counts_every_order(monkeypatch) -> None:
    now = {"s": 100.0}
    monkeypatch.setattr(exposure_module.time, "monotonic", lambda: now["s"])
    store = _store()
    _reserve(store, IntentType.NEW, "a", 1)
    now["s"] = 130.0
    assert store.expire_stale_orders(30.0) == 0
    now["s"] = 130.5
    del store.ttl_release_enabled
    assert store.expire_stale_orders(30.0) == 1
    assert store.global_notional == 0


def test_a_keyless_release_of_an_unknown_order_subtracts_its_notional() -> None:
    store = _store()
    _reserve(store, IntentType.NEW, "", 5)
    store.release_exposure(KEY, OrderIntent(1, "S", "TMFR1", IntentType.NEW, Side.BUY, 1, 2))
    assert store.global_notional == 3
