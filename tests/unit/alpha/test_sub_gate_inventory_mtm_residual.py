"""Residual coverage for the inventory_mtm sub-gate: strict profiles reject an empty daily_pnl as no evidence."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hft_platform.alpha._sub_gates.inventory_mtm import InventoryMtMGate
from hft_platform.alpha.outcomes import Outcome


@pytest.mark.parametrize(
    ("daily", "cost_floor", "expected_floor"),
    [([], None, None), ([], 3.0, 3.0), (None, 2, 2.0)],
)
def test_strict_profile_with_no_daily_rows_fails_for_lack_of_evidence(
    daily: list | None, cost_floor: float | None, expected_floor: float | None
) -> None:
    thresholds: dict = {"_is_strict_profile": True}
    if cost_floor is not None:
        thresholds["cost_floor_per_fill_pts"] = cost_floor
    out = InventoryMtMGate().evaluate(SimpleNamespace(daily_pnl=daily), config=None, thresholds=thresholds)
    assert out.passed is False
    assert out.outcome is Outcome.FAIL
    assert out.details == "STRICT FAIL: daily_pnl is empty (no evidence)"
    assert out.metrics == {
        "realized_pts": 0.0,
        "residual_mtm_pts": 0.0,
        "net_pts": 0.0,
        "cost_floor_per_fill_pts": expected_floor,
        "cost_floor_total_pts": None,
        "n_fills": 0,
    }


def test_loose_profile_with_no_daily_rows_is_not_failed_for_missing_evidence() -> None:
    out = InventoryMtMGate().evaluate(
        SimpleNamespace(daily_pnl=[]), config=None, thresholds={"cost_floor_per_fill_pts": 1.0}
    )
    assert out.passed is True
    assert out.details == "OK"
    assert out.metrics["n_fills"] == 0
