"""Gateway gate and idempotency window: exact edges, and no stale entry after an eviction or a release."""

from __future__ import annotations

import pytest

from hft_platform.contracts.strategy import IntentType, Side, StormGuardState
from hft_platform.gateway import policy as policy_module
from hft_platform.gateway.dedup import IdempotencyStore, RefusalReleaseLedger
from hft_platform.gateway.policy import GatewayPolicy


def _halted(provider) -> GatewayPolicy:
    policy = GatewayPolicy(position_provider=provider)
    policy._startup_holdoff_until = 0.0
    policy.set_halt()
    return policy


def _gate(policy: GatewayPolicy, symbol: str = "TMFR1", qty: int = 1) -> tuple[bool, str]:
    return policy.gate_typed(IntentType.NEW, StormGuardState.NORMAL, "S", symbol, int(Side.SELL), qty)


def _unavailable(symbol: str, strategy_id: str) -> int:
    raise RuntimeError("no position")


@pytest.mark.parametrize("provider", [None, _unavailable, lambda *_: 0, lambda *_: None])
def test_halt_blocks_an_order_whose_reduction_is_not_proven(provider) -> None:
    assert _gate(_halted(provider)) == (False, "HALT")


def test_halt_lets_only_a_named_symbol_reduce() -> None:
    policy = _halted(lambda *_: 2)
    assert _gate(policy) == (True, "HALT_REDUCE_ONLY")
    assert _gate(policy, symbol="") == (False, "HALT")


@pytest.mark.parametrize(("now", "reason"), [(0.25, "STARTUP_HOLDOFF"), (0.5, "OK")])
def test_startup_holdoff_ends_exactly_at_its_deadline(monkeypatch, now, reason) -> None:
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0.5
    monkeypatch.setattr(policy_module.time, "monotonic", lambda: now)
    assert _gate(policy)[1] == reason


def test_the_oldest_strategy_horizon_is_dropped_first() -> None:
    ledger = RefusalReleaseLedger(max_entries=1, max_strategies=2)
    for strategy in ("a", "b", "c", "d"):
        assert ledger.claim(strategy, 5, "k")
    assert ledger.claim("c", 5, "k2") is False
    assert ledger.claim("b", 5, "k2") is False


def _store(size: int) -> IdempotencyStore:
    return IdempotencyStore(window_size=size, persist_enabled=False)


def _committed(size: int, *keys: str) -> IdempotencyStore:
    store = _store(size)
    for key in keys:
        assert store.check_or_reserve(key) is None
        store.commit(key, True, "OK", 1)
    return store


def test_a_repeat_makes_its_key_the_newest_for_the_protected_window() -> None:
    store = _committed(2, "a", "b")
    assert store.check_or_reserve("a") is not None
    assert store.check_or_reserve_protected("c") is None
    assert set(store._records) == {"a", "c"}


def test_an_eviction_by_either_path_leaves_no_entry_for_the_other() -> None:
    store = _committed(2, "a", "b")
    assert store.check_or_reserve("c") is None
    assert store.check_or_reserve_protected("d") is None
    assert set(store._records) == {"c", "d"}

    store = _committed(2, "a", "b")
    assert store.check_or_reserve_protected("c") is None
    assert store.check_or_reserve("d") is None
    assert set(store._records) == {"c", "d"}


@pytest.mark.parametrize("reserve", ["check_or_reserve", "check_or_reserve_protected"])
def test_a_released_key_is_not_evicted_again(reserve) -> None:
    store = _committed(2, "a", "b")
    store.release("a")
    assert store.check_or_reserve_protected("c") is None
    assert getattr(store, reserve)("d") is None
    assert set(store._records) == {"c", "d"}
