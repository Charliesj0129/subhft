"""Residual coverage for the power module: a proportion bound needs observations."""

from __future__ import annotations

import pytest

from hft_platform.alpha._sub_gates.power import _NoEvidence, _wilson_bound


@pytest.mark.parametrize("n", [0.0, -3.0])
def test_wilson_bound_without_observations_is_no_evidence(n: float) -> None:
    with pytest.raises(_NoEvidence, match="no observations for a proportion"):
        _wilson_bound(0.0, n, upper=True)


def test_wilson_bounds_bracket_the_observed_share() -> None:
    lower = _wilson_bound(5.0, 10.0, upper=False)
    upper = _wilson_bound(5.0, 10.0, upper=True)
    assert 0.0 < lower < 0.5 < upper < 1.0
