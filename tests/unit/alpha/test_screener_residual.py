from __future__ import annotations

import numpy as np
import pytest

from hft_platform.alpha import screener


def _project(tmp_path, alpha_id="a1", *, signal=None, cost_floor=None):
    manifest = tmp_path / "research" / "alphas" / alpha_id / "manifest.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("alpha_id: a1\n")
    exp_dir = tmp_path / "research" / "experiments" / alpha_id
    exp_dir.mkdir(parents=True)
    if signal is not None:
        np.save(exp_dir / "signal.npy", signal)
    if cost_floor is not None:
        (exp_dir / "cost_floor.txt").write_text(cost_floor)
    return tmp_path


def _series(n=200):
    rng = np.random.default_rng(3)
    price = 100.0 + np.cumsum(rng.normal(0.0, 0.05, n))
    signal = rng.normal(size=n)
    return np.column_stack([signal, price])


def test_a_structured_signal_array_is_loaded_as_float_columns(tmp_path):
    dtype = [("signal", "f4"), ("mid", "i8")]
    raw = np.array([(0.5, 100), (-0.5, 101)], dtype=dtype)
    np.save(tmp_path / "s.npy", raw)

    loaded = screener._load_signal(tmp_path / "s.npy")

    assert loaded.dtype == np.float64
    assert loaded.tolist() == [[0.5, 100.0], [-0.5, 101.0]]


def test_a_one_dimensional_signal_file_becomes_a_single_column(tmp_path):
    np.save(tmp_path / "s.npy", np.array([1, 2, 3]))

    assert screener._load_signal(tmp_path / "s.npy").shape == (3, 1)


@pytest.mark.parametrize(
    ("content", "expected"),
    [(None, False), ("-0.5", True), ("0.0", False), ("2.5\n", False), ("not a number", False)],
)
def test_the_cost_floor_sidecar_flags_only_a_value_below_the_floor(tmp_path, content, expected):
    sidecar_dir = tmp_path / "research" / "experiments" / "a1"
    sidecar_dir.mkdir(parents=True)
    if content is not None:
        (sidecar_dir / "cost_floor.txt").write_text(content)

    assert screener._cost_floor_breached("a1", tmp_path) is expected


@pytest.mark.parametrize(
    ("trips", "reason"),
    [
        (0, "budget_exceeded:timeout_after_manifest"),
        (1, "budget_exceeded:timeout_before_signal_load"),
        (2, "budget_exceeded:timeout_before_compute"),
        (3, "budget_exceeded:timeout_after_compute"),
    ],
)
def test_the_time_budget_is_checked_between_every_stage_and_is_never_a_kill(tmp_path, monkeypatch, trips, reason):
    root = _project(tmp_path, signal=_series())
    calls = {"n": 0}

    def budget(started):
        calls["n"] += 1
        return calls["n"] == trips + 1

    monkeypatch.setattr(screener, "_budget_exceeded", budget)

    result = screener.cheap_screen("a1", project_root=root)

    assert result.verdict == "unknown"
    assert result.reason == reason


def test_a_signal_below_the_cost_floor_is_killed_with_the_breach_recorded(tmp_path):
    root = _project(tmp_path, signal=_series(), cost_floor="-1.0")

    result = screener.cheap_screen("a1", project_root=root, turnover_kill=10.0)

    assert result.verdict == "kill"
    assert result.reason == "cost_floor_breach"
    assert result.cost_floor_breach is True
