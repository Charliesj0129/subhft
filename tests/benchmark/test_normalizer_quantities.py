"""Exercise quantity validation for both native and converted feed inputs."""

from decimal import Decimal

import numpy as np
import pytest

from hft_platform.feed_adapter.normalizer import _scale_book_levels

_MAX = 2**63 - 1


class _IntWithConversion(int):
    def __int__(self):
        return 2


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0), (_MAX, _MAX), (True, 1), ("7", 7), (3.0, 3), (Decimal("4.0"), 4), (np.int64(6), 6)],
)
def test_priced_levels_keep_valid_quantities_as_int64(value, expected):
    side = _scale_book_levels([1.25], [value], 100)
    assert side.dtype == np.int64
    assert side.tolist() == [[125, expected]]


@pytest.mark.parametrize("value", [-1, _MAX + 1, "-2", np.uint64(2**63), 1.25, Decimal("1.01"), _IntWithConversion(3)])
def test_quantities_outside_int64_or_changed_by_conversion_are_rejected(value):
    with pytest.raises(ValueError, match="invalid quantity"):
        _scale_book_levels([1.25], [value], 100)


def test_filtered_prices_do_not_validate_their_quantities():
    side = _scale_book_levels([0, 101, -1, 100], [None, 0, -1, _MAX], 10_000)
    assert side.dtype == np.int64
    assert side.tolist() == [[1_010_000, 0], [1_000_000, _MAX]]


def test_book_prices_still_round_half_to_even_before_the_int64_check():
    side = _scale_book_levels([1.25, Decimal("1.75")], [1, 2], 2)
    assert side.tolist() == [[2, 1], [4, 2]]
    for price in (0.25, 2**62):
        with pytest.raises(ValueError, match="book price outside int64 range"):
            _scale_book_levels([price], [3], 2)


def test_invalid_quantity_still_takes_priority_over_price_overflow():
    with pytest.raises(ValueError, match="invalid quantity"):
        _scale_book_levels([1e300], [_MAX + 1], 10_000)
