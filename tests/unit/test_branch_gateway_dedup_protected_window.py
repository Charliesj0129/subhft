"""IdempotencyStore protected window: empty keys, committed LRU order, load-time identity guard."""

from __future__ import annotations

from pathlib import Path

import pytest

import hft_platform.gateway.dedup as dedup_module
from hft_platform.gateway.dedup import IdempotencyStore


def _store(window_size: int = 2) -> IdempotencyStore:
    return IdempotencyStore(window_size=window_size, persist_enabled=False)


def _commit(store: IdempotencyStore, key: str, cmd_id: int) -> None:
    assert store.check_or_reserve_protected(key) is None
    store.commit(key, True, "OK", cmd_id)


def test_protected_reserve_ignores_empty_key_without_consuming_a_slot():
    store = _store(window_size=1)

    assert store.check_or_reserve_protected("") is None
    assert store.size() == 0
    assert store.check_or_reserve_protected("order-1") is None
    assert store.size() == 1


def test_protected_hit_on_committed_key_protects_it_from_next_eviction():
    """White-box: the public API never leaves a committed record out of the evictable index."""
    store = _store(window_size=2)
    _commit(store, "a", 1)
    _commit(store, "b", 2)
    store._evictable.pop("a")

    hit = store.check_or_reserve_protected("a")
    assert hit is not None and hit.approved is True and hit.cmd_id == 1
    assert store.check_or_reserve_protected("c") is None

    assert "a" in store._records
    assert "b" not in store._records
    assert store.size() == 2


def test_protected_hit_on_committed_key_keeps_evictable_entry_for_legacy_reserve():
    store = _store(window_size=2)
    _commit(store, "a", 1)
    _commit(store, "b", 2)

    hit = store.check_or_reserve_protected("a")

    assert hit is not None and hit.cmd_id == 1
    assert list(store._committed) == ["b", "a"]
    assert list(store._evictable) == ["b", "a"]


def test_protected_reserve_refuses_unseen_key_when_all_slots_in_flight():
    store = _store(window_size=2)
    assert store.check_or_reserve_protected("a") is None
    assert store.check_or_reserve_protected("b") is None

    refusal = store.check_or_reserve_protected("c")

    assert refusal is not None
    assert refusal.reason_code == "DEDUP_CAPACITY"
    assert refusal.approved is False
    assert refusal.key == ""
    assert store.size() == 2


def test_protected_reserve_refuses_every_new_key_while_recovery_is_incomplete():
    store = _store(window_size=10)
    store._recovery_incomplete = True

    refusal = store.check_or_reserve_protected("fresh")

    assert refusal is not None
    assert refusal.reason_code == "DEDUP_CAPACITY"
    assert store.size() == 0


def test_legacy_reserve_refuses_every_new_key_while_recovery_is_incomplete():
    store = _store(window_size=10)
    store._recovery_incomplete = True

    refusal = store.check_or_reserve("fresh")

    assert refusal is not None
    assert refusal.reason_code == "DEDUP_CAPACITY"
    assert store.size() == 0


def test_load_never_admits_a_record_whose_key_is_blank(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Defensive guard: row validation already rejects blank keys, so a blank-key record needs a faked record class."""
    path = tmp_path / "window.jsonl"
    path.write_bytes(b'{"key": "k1", "approved": true, "reason_code": "OK", "cmd_id": 7}\n')

    class _BlankKeyRecord:
        def __init__(self, key: str, approved: bool | None, reason_code: str, cmd_id: int) -> None:
            self.key = ""
            self.approved = approved
            self.reason_code = reason_code
            self.cmd_id = cmd_id

    monkeypatch.setattr(dedup_module, "IdempotencyRecord", _BlankKeyRecord)
    store = IdempotencyStore(window_size=4, persist_enabled=True, persist_path=str(path))

    store.load()

    assert store.size() == 0
    assert "" not in store._records
    assert list(store._committed) == []
