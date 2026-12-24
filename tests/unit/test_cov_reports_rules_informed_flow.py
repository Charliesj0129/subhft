"""Coverage tests for informed-flow rules: infinite U/D ratios and zero-volume spike guard."""

from __future__ import annotations

import pytest

from hft_platform.reports.models import FlowBar
from hft_platform.reports.rules.informed_flow import score_end_of_session_drift, score_volume_spike


def _bar(up: int, dn: int, *, total_vol: int | None = None, net_flow: int = 0, idx: int = 0) -> FlowBar:
    return FlowBar(
        ts=f"2026-03-27 09:{idx:02d}:00",
        ticks=1,
        total_vol=up + dn if total_vol is None else total_vol,
        uptick_vol=up,
        downtick_vol=dn,
        flat_vol=0,
        ud_ratio=(up / dn) if dn else 1.0,
        net_flow=net_flow,
    )


def _bars(specs: list[tuple[int, int]]) -> list[FlowBar]:
    return [_bar(up, dn, idx=i) for i, (up, dn) in enumerate(specs)]


@pytest.mark.parametrize(
    ("specs", "expected"),
    [
        ([(10, 0)] * 8, 0.0),
        ([(10, 5)] * 2 + [(10, 0)] * 6, 1.0),
        ([(10, 0)] * 2 + [(0, 0)] * 6, -1.0),
    ],
    ids=["both-infinite", "only-eod-infinite", "only-session-infinite"],
)
def test_drift_handles_infinite_ud_ratios(specs: list[tuple[int, int]], expected: float) -> None:
    assert score_end_of_session_drift(_bars(specs)) == expected


def test_drift_infinite_session_with_finite_eod_scores_bearish_not_error() -> None:
    specs = [(10, 0)] * 2 + [(3, 2)] * 6

    assert score_end_of_session_drift(_bars(specs)) == -1.0


def test_volume_spike_with_zero_volume_bar_is_skipped_without_division_error() -> None:
    """A zero-volume bar can only be a spike when the mean is negative (invalid input); it must not divide."""
    zero = _bar(0, 0, total_vol=0, idx=1)
    negative = _bar(0, 0, total_vol=-10, net_flow=5, idx=0)

    score, spikes = score_volume_spike([negative, zero])

    assert spikes == [zero]
    assert score == 0.0
