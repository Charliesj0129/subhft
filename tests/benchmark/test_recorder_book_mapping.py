"""Parity cases for the recorder's five-level ndarray path."""

import numpy as np
import pytest

from hft_platform.recorder.mapper import _book_to_arrays_scaled


class _Scale:
    def __init__(self, scale):
        self.scale = scale

    def price_scale(self, symbol):
        return self.scale


@pytest.mark.parametrize("depth", range(6))
@pytest.mark.parametrize("scale", [3, 10_000, 2_000_000])
def test_book_arrays_match_lists_at_every_depth_and_scale(depth, scale):
    levels = np.array(
        [[3, 0], [1, 5], [2**53 + 1, 2**63 - 1], [-5, -2], [2**63 - 1, 1]],
        dtype=np.int64,
    )[:depth]
    levels.setflags(write=False)
    metadata = _Scale(scale)
    for side in (levels, levels[::-1]):
        expected = _book_to_arrays_scaled(side.tolist(), metadata, "ABC", None)
        prices, volumes = _book_to_arrays_scaled(side, metadata, "ABC", None)
        assert (prices, volumes) == expected
        assert all(type(value) is int for value in prices + volumes)


def test_book_mapping_preserves_per_level_scale_lookups():
    class ChangingScale:
        def __init__(self):
            self.scales = iter([10_000, 100, 2_000_000])

        def price_scale(self, symbol):
            return next(self.scales)

    levels = np.array([[1, 2], [3, 4], [5, 6]], dtype=np.int64)
    assert _book_to_arrays_scaled(levels, ChangingScale(), "ABC", None) == ([100, 30_000, 2], [2, 4, 6])


@pytest.mark.parametrize(
    "levels, expected",
    [
        (np.array([[11], [12]], dtype=np.int64), ([1100, 1200], [0, 0])),
        (np.array([[13, 4, 9]], dtype=np.int64), ([1300], [4])),
        (np.array([[15, 7]], dtype=np.int32), ([1500], [7])),
        (np.array([[None, 7], [15, None]], dtype=object), ([1500], [0])),
    ],
)
def test_other_book_shapes_and_dtypes_keep_the_generic_conversion(levels, expected):
    assert _book_to_arrays_scaled(levels, _Scale(10_000), "ABC", None) == expected
