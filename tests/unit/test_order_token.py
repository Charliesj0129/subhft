"""Order tokens: persisted boot epoch, uniqueness across restarts, fail-closed refusal."""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path

import pytest

from hft_platform.feed_adapter.fubon.order_codec import encode_user_def, translate_adapter_order_kwargs
from hft_platform.order import order_token
from hft_platform.order.order_token import (
    ECHO_GUARD_NS,
    EPOCH_BITS,
    EPOCH_WINDOW,
    REFUSAL_BLOCKED,
    REFUSAL_EXHAUSTED,
    REFUSAL_NOT_PERSISTED,
    REFUSAL_WINDOW_LIVE,
    SAFETY_RESERVE,
    SEQUENCE_BITS,
    SEQUENCE_CAPACITY,
    TOKEN_LENGTH,
    OrderTokenAllocator,
    epoch_path_for,
    persist_next_boot,
)
from tests import module_isolation

_HEX_TOKEN = re.compile(r"[0-9A-F]{6}")
_SECOND_NS = 1_000_000_000
_HOUR_NS = 3_600 * _SECOND_NS


def _free(token: str) -> bool:
    return False


def _boot(path: Path, now_ns: int = 0) -> OrderTokenAllocator:
    alloc = OrderTokenAllocator()
    alloc.boot(str(path), lambda: now_ns)
    return alloc


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "order_token_epoch.json"


@pytest.fixture
def no_fsync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(order_token.os, "fsync", lambda fd: None)


def test_token_layout_fills_exactly_six_hex_digits():
    assert EPOCH_BITS + SEQUENCE_BITS == TOKEN_LENGTH * 4
    assert EPOCH_WINDOW == 1 << EPOCH_BITS
    assert SEQUENCE_CAPACITY == 1 << SEQUENCE_BITS


def test_epoch_path_is_a_sibling_of_the_order_id_map_checkpoint():
    assert epoch_path_for("/var/state/order_id_map.jsonl") == "/var/state/order_token_epoch.json"
    assert epoch_path_for("order_id_map.jsonl") == os.path.join(".", "order_token_epoch.json")


def test_first_boot_issues_the_legacy_series_from_zero(state_path):
    alloc = _boot(state_path)

    assert alloc.ready is True
    assert alloc.epoch == 0
    assert [alloc.next_token(_free) for _ in range(3)] == ["000000", "000001", "000002"]


def test_epoch_is_on_disk_before_the_first_token_is_issued(state_path):
    alloc = _boot(state_path, now_ns=7)

    assert alloc.sequence == 0
    stored = persist_next_boot(str(state_path), 8)
    assert stored == (1, True)
    assert state_path.read_bytes() == b'{"v":1,"boot":1,"recent_ns":[7,8]}'


def test_boot_fsyncs_the_state_file_and_its_directory(state_path, monkeypatch):
    synced: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(order_token.os, "fsync", spy)

    _boot(state_path)

    assert len(synced) == 4


def test_boot_runs_once_per_allocator(state_path):
    alloc = OrderTokenAllocator()

    first = alloc.boot(str(state_path), lambda: 1)
    second = alloc.boot(str(state_path), lambda: 2)

    assert (first, second) == (True, True)
    assert alloc.boot_count == 0
    assert state_path.read_bytes() == b'{"v":1,"boot":0,"recent_ns":[1]}'


def test_restart_never_reissues_a_token_from_the_previous_epochs_within_the_window(state_path, no_fsync):
    seen: set[str] = set()
    per_boot = 500

    for boot in range(EPOCH_WINDOW):
        alloc = _boot(state_path, now_ns=boot * _SECOND_NS)
        tokens = [alloc.next_token(_free) for _ in range(per_boot)]
        assert alloc.boot_count == boot
        assert None not in tokens
        assert {int(str(t), 16) >> SEQUENCE_BITS for t in tokens} == {boot}
        seen.update(str(t) for t in tokens)

    assert len(seen) == EPOCH_WINDOW * per_boot


def test_restart_resumes_from_a_new_epoch_not_from_the_old_sequence(state_path):
    before = _boot(state_path)
    for _ in range(10):
        before.next_token(_free)

    after = _boot(state_path, now_ns=1)

    assert after.boot_count == 1
    assert after.sequence == 0
    assert after.next_token(_free) == f"{1 << SEQUENCE_BITS:06X}"


def test_unpersistable_epoch_refuses_every_token(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    alloc = OrderTokenAllocator()

    ready = alloc.boot(str(blocker / "order_token_epoch.json"), lambda: 0)

    assert ready is False
    assert alloc.ready is False
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED
    assert alloc.next_token(_free, safety=True) is None
    assert alloc.sequence == 0


def test_fsync_failure_refuses_every_token(state_path, monkeypatch):
    def broken(fd: int) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(order_token.os, "fsync", broken)
    alloc = OrderTokenAllocator()

    ready = alloc.boot(str(state_path), lambda: 0)

    assert ready is False
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED


def test_token_is_refused_before_boot(state_path):
    alloc = OrderTokenAllocator()

    assert alloc.booted is False
    assert alloc.next_token(_free) is None
    assert alloc.next_token(_free, safety=True) is None


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"[]",
        b'{"v":2,"boot":1,"recent_ns":[]}',
        b'{"v":1,"boot":-1,"recent_ns":[]}',
        b'{"v":1,"boot":true,"recent_ns":[]}',
        b'{"v":1,"boot":0,"recent_ns":[1,2]}',
        b'{"v":1,"boot":3,"recent_ns":["x"]}',
    ],
)
def test_corrupt_epoch_state_refuses_tokens_and_is_left_untouched(state_path, content):
    state_path.parent.mkdir(parents=True)
    state_path.write_bytes(content)

    alloc = _boot(state_path)

    assert alloc.ready is False
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED
    assert state_path.read_bytes() == content


def test_exhausted_sequence_refuses_new_orders_and_never_wraps(state_path):
    alloc = _boot(state_path)
    limit = SEQUENCE_CAPACITY - SAFETY_RESERVE
    alloc.sequence = limit - 1

    last_new = alloc.next_token(_free)
    refused = [alloc.next_token(_free) for _ in range(3)]

    assert last_new == f"{limit - 1:06X}"
    assert refused == [None, None, None]
    assert alloc.last_refusal == REFUSAL_EXHAUSTED
    assert alloc.sequence == limit


def test_safety_orders_use_the_reserve_and_stop_at_capacity(state_path):
    alloc = _boot(state_path)
    limit = SEQUENCE_CAPACITY - SAFETY_RESERVE
    alloc.sequence = limit

    reserve = [alloc.next_token(_free, safety=True) for _ in range(SAFETY_RESERVE)]
    beyond = alloc.next_token(_free, safety=True)

    assert reserve[0] == f"{limit:06X}"
    assert reserve[-1] == f"{SEQUENCE_CAPACITY - 1:06X}"
    assert len(set(reserve)) == SAFETY_RESERVE
    assert beyond is None
    assert alloc.last_refusal == REFUSAL_EXHAUSTED
    assert alloc.sequence == SEQUENCE_CAPACITY
    assert alloc.next_token(_free) is None


def test_token_already_taken_is_skipped_and_never_returned(state_path):
    alloc = _boot(state_path)
    taken = {"000000", "000001"}

    token = alloc.next_token(lambda t: t in taken)

    assert token == "000002"
    assert alloc.sequence == 3


def test_every_candidate_taken_refuses_after_max_skips(state_path):
    alloc = _boot(state_path)

    token = alloc.next_token(lambda t: True, 16)

    assert token is None
    assert alloc.last_refusal == REFUSAL_BLOCKED
    assert alloc.sequence == 17


def test_64_boots_inside_the_echo_guard_refuse_the_65th(state_path, no_fsync):
    for boot in range(EPOCH_WINDOW):
        assert _boot(state_path, now_ns=boot * _SECOND_NS).ready is True

    refused = _boot(state_path, now_ns=_HOUR_NS)

    assert refused.boot_count == EPOCH_WINDOW
    assert refused.ready is False
    assert refused.next_token(_free) is None
    assert refused.last_refusal == REFUSAL_WINDOW_LIVE


def test_boot_whose_epoch_bits_were_last_used_a_day_ago_is_accepted(state_path, no_fsync):
    for boot in range(EPOCH_WINDOW):
        _boot(state_path, now_ns=boot * _SECOND_NS)
    _boot(state_path, now_ns=_HOUR_NS)

    reused = _boot(state_path, now_ns=_SECOND_NS + ECHO_GUARD_NS)

    assert reused.boot_count == EPOCH_WINDOW + 1
    assert reused.ready is True
    assert reused.next_token(_free) == f"{1 << SEQUENCE_BITS:06X}"


def test_missing_history_for_the_aliased_boot_refuses_instead_of_guessing(state_path):
    state_path.parent.mkdir(parents=True)
    state_path.write_bytes(b'{"v":1,"boot":70,"recent_ns":[0]}')

    alloc = _boot(state_path, now_ns=10 * ECHO_GUARD_NS)

    assert alloc.boot_count == 71
    assert alloc.ready is False
    assert alloc.last_refusal == REFUSAL_WINDOW_LIVE


def test_concurrent_boots_on_one_state_directory_get_distinct_epochs(state_path):
    results: list[int] = []
    guard = threading.Lock()

    def boot_one() -> None:
        boot_count, _ = persist_next_boot(str(state_path), 0)
        with guard:
            results.append(boot_count)

    threads = [threading.Thread(target=boot_one) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == list(range(8))


def test_tokens_at_the_epoch_and_sequence_bounds_satisfy_shioaji_and_fubon_limits(state_path, no_fsync):
    tokens: list[str] = []
    for boot in range(EPOCH_WINDOW):
        alloc = _boot(state_path, now_ns=boot * _SECOND_NS)
        first = alloc.next_token(_free)
        alloc.sequence = SEQUENCE_CAPACITY - SAFETY_RESERVE - 1
        last_new = alloc.next_token(_free)
        alloc.sequence = SEQUENCE_CAPACITY - 1
        last_safety = alloc.next_token(_free, safety=True)
        tokens.extend(str(t) for t in (first, last_new, last_safety))

    assert len(tokens) == EPOCH_WINDOW * 3
    assert len(set(tokens)) == len(tokens)
    for token in tokens:
        assert len(token) == TOKEN_LENGTH == 6
        assert _HEX_TOKEN.fullmatch(token)
        assert encode_user_def(token) == token


def test_fubon_translation_carries_the_token_as_user_def(state_path):
    token = str(_boot(state_path).next_token(_free))

    translated = translate_adapter_order_kwargs(
        {
            "contract_code": "TMFL6",
            "action": "Buy",
            "price": 215.0,
            "qty": 1,
            "tif": "ROD",
            "custom_field": token,
            "price_type": "LMT",
            "product_type": "Future",
        },
        now_ns=lambda: 0,
    )

    assert translated["user_def"] == token
    assert encode_user_def(translated["user_def"]) == token


def test_no_retry_and_repeated_heartbeat_start(state_path):
    allocator = OrderTokenAllocator()
    allocator.join_retry()
    allocator.boot(str(state_path), lambda: 0)
    try:
        allocator._start_heartbeat()
        thread = allocator._hb_thread
        allocator._start_heartbeat()
        assert thread is allocator._hb_thread and thread.is_alive()
    finally:
        allocator.close()


def test_a_heartbeat_left_running_ends_with_its_test(state_path, tmp_path, request):
    assert "_end_order_token_heartbeats" in request.fixturenames
    earlier, left = OrderTokenAllocator(), OrderTokenAllocator()
    earlier.boot(str(tmp_path / "earlier.json"), lambda: 0)
    try:
        with module_isolation.order_heartbeats_ended():
            left.boot(str(state_path), lambda: 0)
            assert left._hb_thread.is_alive()
        assert not left._hb_thread.is_alive()
        assert earlier._hb_thread.is_alive()
    finally:
        earlier.close()
