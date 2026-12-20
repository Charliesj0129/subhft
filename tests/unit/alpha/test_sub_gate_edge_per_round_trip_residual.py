"""Residual coverage for the edge_per_round_trip sub-gate: field readers on bare numbers."""

from __future__ import annotations

from typing import Any

import pytest

from hft_platform.alpha._sub_gates.edge_per_round_trip import _float_field


@pytest.mark.parametrize(
    ("entry", "key", "default", "expected"),
    [
        (12.5, "pnl_pts", 0.0, 12.5),
        (12, "pnl_pts", 9.0, 12.0),
        (12.5, "fills", 0.0, 0.0),
        (12.5, "fills", 7.0, 7.0),
        ({"pnl_pts": 3.5}, "pnl_pts", 0.0, 3.5),
        ({"pnl_pts": None}, "pnl_pts", 5.0, 0.0),
        ({}, "pnl_pts", 5.0, 5.0),
    ],
)
def test_float_field_reads_dict_keys_and_only_pnl_from_bare_numbers(
    entry: Any, key: str, default: float, expected: float
) -> None:
    assert _float_field(entry, key, default) == expected
