"""NEW-only gateway prototype must fail closed without mutating on refusal."""

import numpy as np
import pytest

from hft_platform.hotpath.layout import CMD_KIND, CMD_PRICE, CMD_QTY, CMD_WIDTH, OP_NEW
from hft_platform.hotpath.order_gate import dispatch_new
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL


@pytest.mark.parametrize(
    ("key", "halted", "risk", "price", "qty", "initial", "limit", "full", "expected"),
    [
        (1, False, True, 10, 2, 30, 100, False, 1),
        (0, False, True, 10, 2, 30, 50, False, 0),
        (1, True, True, 10, 2, 30, 50, False, 0),
        (1, False, False, 10, 2, 30, 50, False, 0),
        (1, False, True, 0, 2, 30, 50, False, 0),
        (1, False, True, 10, 0, 30, 50, False, 0),
        (1, False, True, 10, 3, 30, 50, False, 0),
        (1, False, True, 10, 2, 30, 50, True, 0),
        (1, False, True, 2**62, 4, 0, 2**63 - 1, False, 0),
    ],
)
def test_dispatch_kernel_new_fail_closed(key, halted, risk, price, qty, initial, limit, full, expected):
    keys = np.zeros(8, dtype=np.int64)
    exposure = np.array([initial], dtype=np.int64)
    commands = np.zeros((8, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)
    if full:
        cursors[HEAD] = 8
    before_head = cursors[HEAD]
    result = dispatch_new(keys, key, halted, risk, price, qty, exposure, limit, commands, cursors, globals_)
    assert result == expected
    assert exposure[0] == initial + (price * qty if expected else 0)
    assert cursors[HEAD] == before_head + expected
    if expected:
        assert commands[0, CMD_KIND] == OP_NEW
        assert commands[0, CMD_PRICE] == price
        assert commands[0, CMD_QTY] == qty
        assert dispatch_new(keys, key, halted, risk, price, qty, exposure, limit, commands, cursors, globals_) == 0
        assert exposure[0] == initial + price * qty
        assert cursors[HEAD] == before_head + 1
    else:
        assert not keys.any()
        assert cursors[TAIL] == 0
