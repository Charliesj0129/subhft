"""Worst-fill arithmetic fails closed at signed integer boundaries."""

import pytest

from hft_platform.hotpath.risk import INT64_MAX, INT64_MIN, R_OK, S_OVERFLOW, worst_fill_position


@pytest.mark.parametrize(
    ("net", "buys", "sells", "expected"),
    [(0, 2, 3, 3), (2, 1, 4, 3), (-2, 3, 1, 3), (INT64_MAX, 0, 0, INT64_MAX)],
)
def test_worst_fill_position_matches_extremes(net, buys, sells, expected):
    assert worst_fill_position(net, buys, sells) == (R_OK, expected)


@pytest.mark.parametrize(
    ("net", "buys", "sells"),
    [(0, -1, 0), (0, 0, -1), (INT64_MAX, 1, 0), (INT64_MIN, 0, 0), (INT64_MIN + 1, 0, 1)],
)
def test_worst_fill_position_overflow_requires_slow_path(net, buys, sells):
    assert worst_fill_position(net, buys, sells) == (S_OVERFLOW, 0)
