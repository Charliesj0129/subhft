"""DriftBurstDetector construction bounds and the BPV guard for tiny windows."""

from __future__ import annotations

import pytest

from hft_platform.risk import drift_burst_detector as dbd
from hft_platform.risk.drift_burst_detector import DriftBurstDetector


def test_window_above_the_hard_cap_is_rejected():
    with pytest.raises(ValueError, match=f"window_size must be <= {dbd._MAX_WINDOW}"):
        DriftBurstDetector(window_size=dbd._MAX_WINDOW + 1)


def test_window_at_the_hard_cap_is_accepted():
    detector = DriftBurstDetector(window_size=dbd._MAX_WINDOW)

    assert detector._window_size == dbd._MAX_WINDOW
    assert len(detector._returns) == dbd._MAX_WINDOW


@pytest.mark.parametrize("window_size", [9, 0, -1])
def test_window_below_the_floor_is_rejected(window_size):
    with pytest.raises(ValueError, match="window_size must be >= 10"):
        DriftBurstDetector(window_size=window_size)


def test_nonpositive_burst_threshold_is_rejected():
    with pytest.raises(ValueError, match="burst_threshold must be > 0"):
        DriftBurstDetector(burst_threshold=0.0)


def test_bpv_of_an_empty_window_is_the_epsilon_floor_not_a_division_by_zero():
    detector = DriftBurstDetector(window_size=10)

    assert detector._count == 0
    assert detector._compute_bpv() == dbd._EPS


def test_bpv_of_a_single_return_is_the_epsilon_floor_not_a_division_by_zero():
    detector = DriftBurstDetector(window_size=10)
    detector._abs_returns[0] = 0.01
    detector._count = 1
    detector._head = 1

    assert detector._compute_bpv() == dbd._EPS


def test_bpv_of_two_returns_is_the_scaled_adjacent_product():
    detector = DriftBurstDetector(window_size=10)
    detector._abs_returns[0] = 0.01
    detector._abs_returns[1] = 0.02
    detector._count = 2
    detector._head = 0

    assert detector._compute_bpv() == pytest.approx(dbd._MU1_INV_SQ * 0.01 * 0.02)
