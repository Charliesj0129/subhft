"""The simulation that chose the numbers of the bar-study gate measures what the judge measures."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from research.bar_study import judge
from research.bar_study.engine import Result
from research.tools import bar_gate_oc as oc

SAME = {
    "sharpe": "sharpe",
    "sharpe_cost_x1_5": "cost_1.5",
    "sharpe_double_cost": "cost_2.0",
    "sharpe_first_half": "first_half",
    "sharpe_second_half": "second_half",
    "sharpe_without_best_5_days": "without_best_5",
    "active_days": "active",
    "p_value": "p",
}


@pytest.mark.parametrize("family", sorted(oc.TRUE))
def test_the_measures_are_those_of_the_judge(family: str) -> None:
    gross, cost = oc.draw(np.random.default_rng(1), oc.TRUE[family], 1.2, 2, oc.HELDOUT)
    fast = oc.measure(gross, cost)
    days = pd.bdate_range("2017-06-01", periods=oc.HELDOUT)
    for i in range(2):
        daily = pd.DataFrame({"gross": gross[i], "cost": cost[i]}, index=days)
        slow = judge.measure(Result(daily, 1, 0, 0), (days[0], days[-1]))
        assert {k: float(fast[v][i]) for k, v in SAME.items()} == pytest.approx({k: slow[k] for k in SAME})


def test_the_gates_in_rules_yaml_are_read_as_written() -> None:
    assert oc.shipped("discovery_gate") == {"sharpe": 0.75, "cost_1.5": 0.0, "active": 30.0}
    assert oc.shipped("heldout_gate") == {"cost_1.5": 0.0, "active": 15.0, "p": 0.01}
    assert oc.shipped("strong_gate") == oc.OLD_HELDOUT


def test_a_gate_stops_what_misses_any_floor() -> None:
    found = {"sharpe": np.array([0.8, 0.8, 0.7]), "p": np.array([0.001, 0.2, 0.001])}
    assert oc.passes(found, {"sharpe": 0.75, "p": 0.01}).tolist() == [True, False, False]


def test_the_size_that_passes_four_times_in_five() -> None:
    assert oc.at_80([0.0, 1.0, 2.0], [0.0, 0.6, 1.0]) == pytest.approx(1.5)
    assert oc.at_80([0.0, 1.0], [0.0, 0.5]) == float("inf")
