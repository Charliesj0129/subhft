"""Branch coverage for the pure-Python body of fast_gate._check_order.

The function is numba-compiled, so coverage never sees its branches when the
compiled form runs. ``py_func`` is the same source executed by the
interpreter, and the compiled form must agree with it on every input.
"""

from __future__ import annotations

import numpy as np
import pytest

from hft_platform.risk.fast_gate import _check_order

MAX_PRICE = 1_000_000
MAX_QTY = 10


def _flag(value: int) -> np.ndarray:
    return np.array([value], dtype=np.uint8)


CASES = [
    pytest.param(100, 1, 0, True, 0, id="ok_mid_range"),
    pytest.param(MAX_PRICE, MAX_QTY, 0, True, 0, id="ok_exactly_at_both_caps"),
    pytest.param(1, 1, 0, True, 0, id="ok_smallest_positive_price_and_qty"),
    pytest.param(100, 1, 1, False, 1, id="kill_switch_set"),
    pytest.param(0, 1, 0, False, 2, id="zero_price"),
    pytest.param(-5, 1, 0, False, 2, id="negative_price"),
    pytest.param(MAX_PRICE + 1, 1, 0, False, 3, id="price_one_over_cap"),
    pytest.param(100, 0, 0, False, 5, id="zero_qty"),
    pytest.param(100, -3, 0, False, 5, id="negative_qty"),
    pytest.param(100, MAX_QTY + 1, 0, False, 4, id="qty_one_over_cap"),
]


@pytest.mark.parametrize(("price", "qty", "kill", "expected_ok", "expected_code"), CASES)
def test_check_order_returns_expected_code_for_each_gate(price, qty, kill, expected_ok, expected_code):
    result = _check_order.py_func(price, qty, MAX_PRICE, MAX_QTY, _flag(kill))

    assert result == (expected_ok, expected_code)


@pytest.mark.parametrize(("price", "qty", "kill", "expected_ok", "expected_code"), CASES)
def test_check_order_compiled_form_matches_python_form(price, qty, kill, expected_ok, expected_code):
    compiled = _check_order(price, qty, MAX_PRICE, MAX_QTY, _flag(kill))

    assert compiled == _check_order.py_func(price, qty, MAX_PRICE, MAX_QTY, _flag(kill))
    assert compiled == (expected_ok, expected_code)


def test_check_order_kill_switch_outranks_every_other_rejection():
    code = _check_order.py_func(-1, -1, MAX_PRICE, MAX_QTY, _flag(1))

    assert code == (False, 1)


def test_check_order_price_rejection_outranks_qty_rejection():
    over_price_over_qty = _check_order.py_func(MAX_PRICE + 1, MAX_QTY + 1, MAX_PRICE, MAX_QTY, _flag(0))
    bad_price_bad_qty = _check_order.py_func(0, 0, MAX_PRICE, MAX_QTY, _flag(0))

    assert over_price_over_qty == (False, 3)
    assert bad_price_bad_qty == (False, 2)


def test_check_order_nonzero_kill_byte_counts_as_set():
    result = _check_order.py_func(100, 1, MAX_PRICE, MAX_QTY, _flag(255))

    assert result == (False, 1)
