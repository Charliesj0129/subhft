"""The numeric prototype rejects collisions rather than overwriting a key."""

import numpy as np

from hft_platform.hotpath.order_gate import CAPACITY, DUPLICATE, INVALID_KEY, RESERVED, check_or_reserve


def test_idempotency_slot_rejects_collisions_and_duplicates() -> None:
    keys = np.zeros(4, dtype=np.int64)
    assert check_or_reserve(keys, 1) == RESERVED
    assert check_or_reserve(keys, 1) == DUPLICATE
    assert check_or_reserve(keys, 5) == RESERVED
    assert check_or_reserve(keys, 9) == RESERVED
    assert check_or_reserve(keys, 13) == RESERVED
    assert check_or_reserve(keys, 17) == CAPACITY
    assert check_or_reserve(keys, 1) == DUPLICATE
    assert check_or_reserve(keys, 0) == INVALID_KEY
    assert check_or_reserve(keys, -1) == INVALID_KEY
    assert check_or_reserve(np.zeros(0, dtype=np.int64), 1) == CAPACITY
