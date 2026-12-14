"""ADR-010: one drawdown definition for the sub-gate, ``MakerEngine`` and Gate C's core check.

``MakerEngine`` used to divide each fall by the running peak of cumulative PnL at that moment,
floored at 1e-9, with equity starting at zero. A run that lost on its first day reported the
loss times 1e9, and ``gate_c.max_drawdown`` (blocking) failed whatever the run earned later.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import pytest

from hft_platform.alpha._gate_c import _drawdown_check, _maker_core_checks
from hft_platform.alpha._sub_gates.common import MaxDrawdownGate
from hft_platform.alpha.outcomes import Outcome
from hft_platform.alpha.stats import drawdown_share_of_peak, peak_drawdown
from research.backtest.cost_models import CostModel
from research.backtest.maker_engine import MakerEngine

_MAKER_CEILING = 0.15  # vm_ul6_strict_v2: maker max_drawdown_pct 15


@dataclass
class _ZeroCost(CostModel):
    label: str = "zero"

    def apply(self, gross: float, n_fills: int) -> float:
        return gross


@dataclass
class _NoFillModel:
    label: str = "none"
    queue_fraction: float = 0.5


class _DaySource:
    """One opaque event per day: the day's net PnL in points, read back by ``_DayPnlEngine``."""

    _host = "fake"
    _port = 0

    def __init__(self, pnl_by_day: dict[str, float]) -> None:
        self._pnl = pnl_by_day

    def health_check(self) -> None:
        return None

    def available_dates(self, symbol: str) -> list[str]:
        return list(self._pnl)

    def load_day(self, symbol: str, date: str) -> list[Any]:
        value = self._pnl[date]
        if isinstance(value, list):  # a day run more than once: one value per run
            return [value.pop(0)]
        return [value]


class _DayPnlEngine(MakerEngine):
    """The real engine from the day's fills onward; the order simulation is replaced by a round
    trip whose gross is the day's prescribed PnL (buy at 1000 points, sell at 1000 + pnl)."""

    def _run_day(self, strategy: Any, events: list[Any]) -> tuple[list[dict], int, int, int]:
        scale = 1_000_000
        pnl = float(events[0])
        buy, sell = 1000 * scale, round((1000 + pnl) * scale)
        fills = [
            {"side": "buy", "price": buy, "qty": 1, "ts": 1, "scale": scale},
            {"side": "sell", "price": sell, "qty": 1, "ts": 2, "scale": scale},
        ]
        return fills, 0, sell, sell


def _engine_result(days: dict[str, float]) -> Any:
    """The engine's result for ``days`` (date -> net PnL in points), run in the mapping's order."""
    engine = _DayPnlEngine(fill_model=_NoFillModel(), cost_model=_ZeroCost(), ck_source=_DaySource(days))  # type: ignore[arg-type]
    result = engine.run(strategy=object(), instrument="TEST", dates=list(days), pipeline_mode="strict")  # type: ignore[arg-type]
    # the fake produced the prescribed days
    assert [(row["date"], row["pnl_pts"]) for row in result.daily_pnl] == list(days.items())
    return result


def _engine_drawdown(daily: list[float]) -> float:
    return float(_engine_result({f"2026-01-{i + 1:02d}": value for i, value in enumerate(daily)}).max_drawdown)


def _sub_gate_share(daily: list[float]) -> float | None:
    result = type("R", (), {"daily_pnl": daily})()
    pct = MaxDrawdownGate().evaluate(result, None, {"max_drawdown_pct": 15.0}).metrics["max_dd_pct"]
    return None if pct is None else pct / 100.0


# --- the definition ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("daily", "fall", "peak"),
    [
        ([], 0.0, 0.0),
        ([10.0, 20.0], 0.0, 30.0),
        ([100.0, -30.0, 50.0], 30.0, 120.0),
        ([-5.0, -5.0], 5.0, -5.0),
        ([-10.0, 200.0, -20.0], 20.0, 190.0),
    ],
)
def test_peak_drawdown_is_the_largest_fall_and_the_highest_peak(daily: list[float], fall: float, peak: float) -> None:
    assert peak_drawdown(daily) == (fall, peak)


def test_drawdown_share_of_peak_divides_by_the_highest_peak_not_the_running_one() -> None:
    # Falls 30 from a running peak of 100; the series later peaks at 120.
    assert drawdown_share_of_peak([100.0, -30.0, 50.0]) == pytest.approx(30.0 / 120.0)


def test_drawdown_share_of_peak_is_zero_without_a_fall_and_for_no_days() -> None:
    assert drawdown_share_of_peak([]) == 0.0
    assert drawdown_share_of_peak([5.0, 5.0]) == 0.0


@pytest.mark.parametrize(
    "daily",
    [
        [-5.0, -5.0],  # fell further
        [-100.0],  # one losing day
        [-100.0, 1.0, 1.0],  # under water throughout, never fell after day one
        [-10.0, 10.0],  # back to zero, never above it
        [0.0, 0.0, 0.0],  # never moved
    ],
)
def test_drawdown_share_of_peak_is_unbounded_when_the_run_was_never_above_zero(daily: list[float]) -> None:
    """Review finding: testing the fall first reported 0.0, "no drawdown", for a run under water throughout."""
    assert drawdown_share_of_peak(daily) == math.inf


# --- the engine ----------------------------------------------------------------------------------


def test_engine_drawdown_of_a_first_day_loss_followed_by_gains_is_not_the_loss_times_1e9() -> None:
    """The defect: -10 on day one, then +5,000 in total, reported 1e10 and failed a 0.15 ceiling."""
    daily = [-10.0] + [100.0] * 50
    drawdown = _engine_drawdown(daily)
    assert drawdown == 0.0
    assert drawdown <= _MAKER_CEILING


def test_engine_drawdown_of_a_small_early_peak_is_measured_against_the_final_peak() -> None:
    """Old formula: +5 then -100 was 2,000% of the running peak, whatever followed."""
    daily = [5.0, -100.0] + [100.0] * 20
    assert _engine_drawdown(daily) == pytest.approx(100.0 / 1905.0)


@pytest.mark.parametrize(
    "daily",
    [
        [100.0, -30.0, 50.0],
        [-10.0, 200.0, -20.0, 40.0],
        [50.0, 50.0, -120.0, 300.0, -10.0],
        [10.0, 20.0, 30.0],
    ],
)
def test_engine_drawdown_equals_the_max_drawdown_sub_gate_on_the_same_days(daily: list[float]) -> None:
    assert _engine_drawdown(daily) == pytest.approx(_sub_gate_share(daily))


@pytest.mark.parametrize("daily", [[-10.0, -5.0, 3.0], [-100.0, 1.0, 1.0], [-100.0]])
def test_engine_drawdown_of_a_run_never_above_zero_is_unbounded(daily: list[float]) -> None:
    assert _engine_drawdown(daily) == math.inf


def test_engine_drawdown_reads_the_days_in_date_order_as_the_sub_gate_does() -> None:
    """Run order 01-02, 01-01, 01-03 reads as -30, +100, +50 (no fall); by date it is +100, -30, +50."""
    result = _engine_result({"2026-01-02": -30.0, "2026-01-01": 100.0, "2026-01-03": 50.0})
    assert result.max_drawdown == pytest.approx(30.0 / 120.0)
    sub_gate = MaxDrawdownGate().evaluate(result, None, {"max_drawdown_pct": 15.0})
    assert sub_gate.metrics["max_dd_pct"] == pytest.approx(100.0 * result.max_drawdown)


def test_engine_drawdown_adds_the_rows_of_one_date_as_the_sub_gate_does() -> None:
    """A day run twice gives two rows for one date; read row by row, +100, -50, +50 falls by half."""
    source = _DaySource({"2026-01-01": 100.0, "2026-01-02": [-50.0, 50.0]})  # type: ignore[dict-item]
    engine = _DayPnlEngine(fill_model=_NoFillModel(), cost_model=_ZeroCost(), ck_source=source)  # type: ignore[arg-type]
    result = engine.run(
        strategy=object(),  # type: ignore[arg-type]
        instrument="TEST",
        dates=["2026-01-01", "2026-01-02", "2026-01-02"],
        pipeline_mode="strict",
    )
    assert [row["pnl_pts"] for row in result.daily_pnl] == [100.0, -50.0, 50.0]
    assert result.max_drawdown == 0.0
    assert MaxDrawdownGate().evaluate(result, None, {"max_drawdown_pct": 15.0}).metrics["max_dd_pct"] == 0.0


# --- Gate C's core check -------------------------------------------------------------------------


def _core_drawdown_entry(max_drawdown: Any) -> dict:
    entries = _maker_core_checks(
        sharpe_is=5.0,
        winning_day_pct=70.0,
        pnl_per_fill=3.0,
        max_drawdown=max_drawdown,
        total_fills=100,
        thresholds={"max_drawdown_pct": 15},
    )
    return next(entry for entry in entries if entry["name"] == "gate_c.max_drawdown")


def test_core_drawdown_check_passes_a_first_day_loss_the_run_recovered_from() -> None:
    entry = _core_drawdown_entry(_engine_drawdown([-10.0] + [100.0] * 50))
    assert entry["outcome"] == Outcome.PASS.value


def test_core_drawdown_check_still_fails_a_drawdown_above_the_ceiling() -> None:
    entry = _core_drawdown_entry(_engine_drawdown([100.0, -30.0, 50.0]))  # 25% of the peak
    assert entry["outcome"] == Outcome.FAIL.value
    assert entry["metrics"]["value"] == pytest.approx(0.25)


def test_core_drawdown_check_passes_exactly_at_the_ceiling() -> None:
    assert _drawdown_check(0.15, 0.15)["outcome"] == Outcome.PASS.value
    assert _drawdown_check(0.1500001, 0.15)["outcome"] == Outcome.FAIL.value


@pytest.mark.parametrize("daily", [[-100.0, 1.0, 1.0], [-10.0, 10.0], [-100.0]])
def test_core_drawdown_check_fails_a_run_under_water_throughout_where_the_sub_gate_cannot_measure(
    daily: list[float],
) -> None:
    """The one place the two checks differ (ADR-010): neither lets the run pass."""
    entry = _core_drawdown_entry(_engine_drawdown(daily))
    assert entry["outcome"] == Outcome.FAIL.value
    assert entry["metrics"]["unbounded"] is True
    sub_gate = MaxDrawdownGate().evaluate(type("R", (), {"daily_pnl": daily})(), None, {"max_drawdown_pct": 15.0})
    assert sub_gate.outcome == Outcome.INSUFFICIENT_SAMPLE
    assert sub_gate.passed is False


def test_core_drawdown_check_fails_an_unbounded_drawdown_instead_of_calling_it_missing() -> None:
    entry = _core_drawdown_entry(math.inf)
    assert entry["outcome"] == Outcome.FAIL.value
    assert entry["metrics"] == {"value": None, "threshold": 0.15, "unbounded": True}
    assert "never above zero" in entry["details"]


@pytest.mark.parametrize("value", [None, float("nan"), -math.inf, "x"])
def test_core_drawdown_check_reports_a_missing_or_malformed_value_as_an_error(value: Any) -> None:
    assert _core_drawdown_entry(value)["outcome"] == Outcome.ERROR.value
