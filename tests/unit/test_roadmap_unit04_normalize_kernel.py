"""Check the decoded integer kernel's arithmetic and fail-closed boundaries."""

import numpy as np
import pytest

from hft_platform.hotpath.unit04_normalize import normalize_integer_fill


@pytest.mark.parametrize("side", [0, 1])
def test_normalize_integer_fill_scales_and_preserves_timestamp(side):
    output = np.zeros(4, dtype=np.int64)
    ts = 1_700_000_000_000_000_001
    assert normalize_integer_fill(output, np.array([101, 2, side, ts, 10_000], dtype=np.int64))
    assert tuple(output) == (1_010_000, 2, side, ts)


@pytest.mark.parametrize(
    "price,qty,side,ts,scale",
    [
        (-1, 1, 0, 1_700_000_000_000_000_001, 10_000),
        (1, 0, 0, 1_700_000_000_000_000_001, 10_000),
        (1, 1, 2, 1_700_000_000_000_000_001, 10_000),
        (1, 1, 0, 0, 10_000),
        (1, 1, 0, 1_700_000_000_000_000_001, 0),
        (9_223_372_036_854_775_807, 1, 0, 1_700_000_000_000_000_001, 2),
    ],
)
def test_normalize_integer_fill_rejects_invalid_inputs_without_mutation(price, qty, side, ts, scale):
    output = np.full(4, 7, dtype=np.int64)
    assert not normalize_integer_fill(output, np.array([price, qty, side, ts, scale], dtype=np.int64))
    assert tuple(output) == (7, 7, 7, 7)


def test_normalize_integer_fill_rejects_short_arrays_without_mutation():
    output = np.full(4, 7, dtype=np.int64)
    assert not normalize_integer_fill(output, np.ones(4, dtype=np.int64))
    assert tuple(output) == (7, 7, 7, 7)
    short = np.full(3, 7, dtype=np.int64)
    assert not normalize_integer_fill(short, np.ones(5, dtype=np.int64))
    assert tuple(short) == (7, 7, 7)
