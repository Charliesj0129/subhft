"""Residual coverage for the monthly_distribution sub-gate: its PnL helper on bare numbers."""

from __future__ import annotations

from typing import Any

import pytest

from hft_platform.alpha._sub_gates.monthly_distribution import _pnl


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"pnl_pts": 12.5, "date": "2026-01-02"}, 12.5),
        ({"date": "2026-01-02"}, 0.0),
        (-3, -3.0),
        (4.25, 4.25),
        ("7.5", 7.5),
    ],
)
def test_pnl_reads_the_dict_field_or_the_bare_number(entry: Any, expected: float) -> None:
    value = _pnl(entry)
    assert value == expected
    assert isinstance(value, float)
