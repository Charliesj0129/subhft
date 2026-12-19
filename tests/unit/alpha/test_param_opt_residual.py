"""Residual coverage for alpha._param_opt: empty grids, zero-objective best and non-positive base Sharpe stress."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest

from hft_platform.alpha import _param_opt
from hft_platform.alpha._param_opt import _evaluate_stress_backtest, _optimize_parameters
from hft_platform.alpha._validation_types import ValidationConfig


@dataclass
class _Result:
    sharpe_is: float = 1.0
    sharpe_oos: float = 0.5
    max_drawdown: float = -0.05
    turnover: float = 0.5
    run_id: str = "run-base"
    config_hash: str = "hash-base"
    equity_curve: np.ndarray | None = None

    def __post_init__(self) -> None:
        if self.equity_curve is None:
            self.equity_curve = np.linspace(100.0, 110.0, 50)


@dataclass
class _BacktestConfig:
    signal_threshold: float = 0.3
    cost_per_side_pts: float | None = 0.75
    submit_ack_latency_ms: float = 36.0
    modify_ack_latency_ms: float = 43.0
    cancel_ack_latency_ms: float = 47.0
    live_uplift_factor: float = 1.5
    latency_profile_id: str = "sim"


def _runner(result: _Result) -> type:
    class _Runner:
        def __init__(self, alpha: Any, cfg: Any) -> None:
            self.cfg = cfg

        def run(self) -> _Result:
            return result

    return _Runner


def _row(threshold: float, objective: float, *, sharpe_is: float = 0.5, sharpe_oos: float = 0.4) -> dict[str, Any]:
    return {
        "signal_threshold": threshold,
        "objective": objective,
        "sharpe_is": sharpe_is,
        "sharpe_oos": sharpe_oos,
        "max_drawdown": -0.05,
        "turnover": 0.5,
    }


def _optimize(rows: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(_param_opt, "_run_grid_parallel", lambda **_kwargs: rows)
    return _optimize_parameters(
        alpha=object(),
        base_cfg=_BacktestConfig(),
        base_result=_Result(),
        config=ValidationConfig(alpha_id="a", data_paths=["d.npz"], enable_param_optimization=True),
        runner_cls=_runner(_Result()),
    )


def test_optimization_with_no_grid_rows_fails_with_a_no_trials_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _optimize([], monkeypatch)
    assert result == {
        "enabled": True,
        "passed": False,
        "objective": "risk_adjusted",
        "selected_signal_threshold": 0.3,
        "selected_row": None,
        "grid": [],
        "trials": [],
        "risks": {"no_trials": True},
    }


def test_zero_valued_best_objective_keeps_the_neighbor_ratio_at_one(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(0.1, -1.0), _row(0.3, 0.0), _row(0.5, -2.0)]
    result = _optimize(rows, monkeypatch)
    assert result["selected_signal_threshold"] == 0.3
    assert result["neighbor_objective_ratio"] == 1.0
    assert result["risks"]["plateau_risk"] is False


def test_single_row_grid_has_no_neighbors_and_keeps_the_neighbor_ratio_at_one(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _optimize([_row(0.3, 0.7)], monkeypatch)
    assert result["neighbor_objective_ratio"] == 1.0
    assert result["risks"]["boundary_risk"] is True
    assert result["risks"]["plateau_risk"] is False
    assert result["passed"] is False
    assert result["selection_trials"] == 1


def test_positive_best_objective_with_weak_neighbors_flags_plateau_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(0.1, 0.1), _row(0.3, 1.0), _row(0.5, 0.2)]
    result = _optimize(rows, monkeypatch)
    assert result["neighbor_objective_ratio"] == pytest.approx(0.15)
    assert result["risks"]["plateau_risk"] is True
    assert result["passed"] is False


@pytest.mark.parametrize(
    ("base_sharpe", "stress_sharpe", "expected_pass", "expected_ratio"),
    [
        (-0.2, 0.1, True, -0.5),
        (-0.2, -0.1, False, 0.5),
        (0.0, 0.0, True, None),
        (0.0, -0.01, False, None),
    ],
)
def test_stress_with_non_positive_base_sharpe_compares_against_the_absolute_floor(
    base_sharpe: float, stress_sharpe: float, expected_pass: bool, expected_ratio: float | None
) -> None:
    config = ValidationConfig(
        alpha_id="a", data_paths=["d.npz"], min_sharpe_oos=0.0, min_stress_sharpe_ratio=0.5, max_abs_drawdown=0.3
    )
    stress_result = _Result(sharpe_oos=stress_sharpe, max_drawdown=-0.1, run_id="run-stress")
    report = _evaluate_stress_backtest(
        alpha=object(),
        base_cfg=_BacktestConfig(),
        base_result=_Result(sharpe_oos=base_sharpe),
        config=config,
        runner_cls=_runner(stress_result),
    )
    assert report["checks"]["sharpe_resilience"] is expected_pass
    assert report["checks"]["drawdown_limit"] is True
    assert report["passed"] is expected_pass
    assert report["stress_sharpe_ratio_vs_base"] == expected_ratio
    assert report["base_sharpe_oos"] == base_sharpe
    assert report["stress_run_id"] == "run-stress"
