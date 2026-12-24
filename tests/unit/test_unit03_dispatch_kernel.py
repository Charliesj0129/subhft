"""NEW-only gate must fail closed without mutating on refusal."""

import numpy as np
import pytest

from hft_platform.hotpath.layout import CMD_KIND, CMD_PRICE, CMD_QTY, CMD_SIDE, CMD_SYM, CMD_WIDTH, OP_NEW, SIDE_SELL
from hft_platform.hotpath.order_gate import ADMITTED, REFUSED_DUPLICATE, ST_EXPOSURE, T_ID, admit_new, new_gate_state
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
    wm, tab, st = new_gate_state(1, 16, initial)
    commands = np.zeros((8, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)
    if full:
        cursors[HEAD] = 8
    before_head = cursors[HEAD]

    def send():
        return admit_new(
            wm, tab, st, 0, key, halted, risk, 5, SIDE_SELL, price, qty, 1, limit, 0, commands, cursors, globals_
        )

    result = send()
    assert (result == ADMITTED) == bool(expected)
    assert st[ST_EXPOSURE] == initial + (price * qty if expected else 0)
    assert cursors[HEAD] == before_head + expected
    if expected:
        assert commands[0, CMD_KIND] == OP_NEW
        assert commands[0, CMD_PRICE] == price
        assert commands[0, CMD_QTY] == qty
        assert commands[0, CMD_SYM] == 5
        assert commands[0, CMD_SIDE] == SIDE_SELL
        assert send() == REFUSED_DUPLICATE
        assert st[ST_EXPOSURE] == initial + price * qty
        assert cursors[HEAD] == before_head + 1
    else:
        assert not tab[T_ID].any()
        assert not wm.any()
        assert cursors[TAIL] == 0
