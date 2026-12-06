"""Bounded collision handling for the offline idempotency kernel."""

import numpy as np

from hft_platform.hotpath.order_gate import CAPACITY, DUPLICATE, INVALID_KEY, RESERVED, check_or_reserve


def test_colliding_keys_reserve_and_remain_distinct() -> None:
    keys = np.zeros(4, dtype=np.int64)
    assert check_or_reserve(keys, 1) == RESERVED
    assert check_or_reserve(keys, 5) == RESERVED
    assert check_or_reserve(keys, 9) == RESERVED
    assert check_or_reserve(keys, 5) == DUPLICATE
    assert check_or_reserve(keys, 13) == RESERVED
    assert check_or_reserve(keys, 17) == CAPACITY
    assert check_or_reserve(keys, 1) == DUPLICATE
    assert check_or_reserve(keys, 0) == INVALID_KEY


def test_empty_key_table_fails_closed() -> None:
    assert check_or_reserve(np.zeros(0, dtype=np.int64), 1) == CAPACITY


def test_collision_probe_limit_fails_closed_with_free_slots() -> None:
    keys = np.zeros(256, dtype=np.int64)
    for i in range(128):
        assert check_or_reserve(keys, 1 + i * 256) == RESERVED
    assert check_or_reserve(keys, 1 + 127 * 256) == DUPLICATE
    assert check_or_reserve(keys, 1 + 128 * 256) == CAPACITY
    assert np.count_nonzero(keys) == 128
