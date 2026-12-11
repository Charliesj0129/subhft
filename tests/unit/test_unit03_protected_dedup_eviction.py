"""Protected unresolved identities survive eviction; committed decisions age out."""

import pytest

from hft_platform.gateway.dedup import IdempotencyStore


@pytest.mark.parametrize("window_size", [4, 10_000])
def test_committed_lifecycle_evicts_oldest_while_inflight_stays_protected(window_size):
    store = IdempotencyStore(window_size=window_size, persist_enabled=False)
    assert store.check_or_reserve_protected("inflight") is None
    for i in range(window_size * 5):
        key = f"order-{i}"
        assert store.check_or_reserve_protected(key) is None
        store.commit(key, i % 2 == 0, "finished", i)
    assert store.check_or_reserve_protected("inflight").approved is None
    assert store.check_or_reserve_protected(f"order-{window_size * 5 - 1}").approved is False
    assert store.size() == window_size


def test_legacy_reservation_does_not_evict_protected_identity():
    store = IdempotencyStore(window_size=1, persist_enabled=False)
    assert store.check_or_reserve_protected("unknown") is None

    refusal = store.check_or_reserve("other")

    assert refusal is not None and refusal.reason_code == "DEDUP_CAPACITY"
    original = store.check_or_reserve_protected("unknown")
    assert original is not None and original.approved is None


def test_protected_reservation_evicts_oldest_committed_decision_after_reload(tmp_path):
    path = str(tmp_path / "dedup.jsonl")
    before = IdempotencyStore(window_size=3, persist_enabled=True, persist_path=path)
    for key in ("old", "new"):
        assert before.check_or_reserve_protected(key) is None
        before.commit(key, True, "sent", 1)
    assert before.check_or_reserve_protected("inflight") is None
    assert before.check_or_reserve_protected("old").approved is True
    before.persist()
    recovered = IdempotencyStore(window_size=3, persist_enabled=True, persist_path=path)
    recovered.load()
    assert recovered.check_or_reserve_protected("next") is None
    assert recovered.check_or_reserve_protected("inflight").approved is None
    assert recovered.check_or_reserve_protected("old").approved is True
    assert "new" not in recovered._records


def test_legacy_reservation_cannot_evict_recovered_identity(tmp_path):
    path = str(tmp_path / "dedup.jsonl")
    before = IdempotencyStore(window_size=1, persist_enabled=True, persist_path=path)
    assert before.check_or_reserve_protected("unknown") is None
    before.persist()
    recovered = IdempotencyStore(window_size=1, persist_enabled=True, persist_path=path)
    recovered.load()

    refusal = recovered.check_or_reserve("other")

    assert refusal is not None and refusal.reason_code == "DEDUP_CAPACITY"
    assert recovered.check_or_reserve_protected("unknown") is not None


def test_legacy_reservation_evicts_only_unprotected_lru():
    store = IdempotencyStore(window_size=3, persist_enabled=False)
    assert store.check_or_reserve_protected("protected") is None
    assert store.check_or_reserve("old") is None
    assert store.check_or_reserve("recent") is None
    assert store.check_or_reserve("old") is not None
    assert store.check_or_reserve("new") is None
    assert store.check_or_reserve_protected("protected") is not None
    assert store.check_or_reserve("old") is not None
    assert store.check_or_reserve("recent") is None


def test_protected_hit_upgrades_legacy_identity_until_release():
    store = IdempotencyStore(window_size=1, persist_enabled=False)
    assert store.check_or_reserve("order") is None
    assert store.check_or_reserve_protected("order") is not None
    assert store.check_or_reserve("other").reason_code == "DEDUP_CAPACITY"
    store.release("order")
    assert store.check_or_reserve("other") is None
