"""Residual coverage for hft_platform.alpha.pool: branches the broader suites leave unexercised."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from hft_platform.alpha.experiments import ExperimentTracker
from hft_platform.alpha.pool import (
    _mean_variance,
    _pool_metric,
    _zscore_rows,
    compute_correlation_payload,
    evaluate_marginal_alpha,
    flag_redundant_pairs,
    load_pool_signals_from_experiments,
    marginal_contribution_test,
    optimize_pool_weights,
    recompute_pool_correlations,
)


def _log(tracker: ExperimentTracker, run_id: str, alpha_id: str, signals: np.ndarray | None) -> Path:
    tracker.log_run(
        run_id=run_id,
        alpha_id=alpha_id,
        config_hash=f"hash-{run_id}",
        data_paths=[],
        metrics={},
        gate_status={},
        scorecard_payload={"alpha": alpha_id},
        backtest_report_payload={},
        signals=signals,
        run_stamp={},
    )
    return tracker.runs_dir / run_id


def test_flag_redundant_pairs_skips_pairs_below_threshold_and_sorts_by_abs_corr():
    payload = {
        "alpha_ids": ["a", "b", "c"],
        "pearson_matrix": [
            [1.0, 0.75, 0.1],
            [0.75, 1.0, -0.95],
            [0.1, -0.95, 1.0],
        ],
    }

    pairs = flag_redundant_pairs(payload, threshold=0.7)

    assert [(p["alpha_a"], p["alpha_b"]) for p in pairs] == [("b", "c"), ("a", "b")]
    assert [p["correlation"] for p in pairs] == [-0.95, 0.75]
    assert {p["metric"] for p in pairs} == {"pearson"}


def test_flag_redundant_pairs_threshold_is_inclusive_and_all_below_gives_empty():
    payload = {"alpha_ids": ["a", "b"], "pearson_matrix": [[1.0, 0.5], [0.5, 1.0]]}

    assert flag_redundant_pairs(payload, threshold=0.5)[0]["correlation"] == 0.5
    assert flag_redundant_pairs(payload, threshold=0.51) == []


def test_compute_correlation_payload_sample_step_subsamples_columns():
    signals = {
        "a": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0],
        "b": [8.0, 1.0, 7.0, 2.0, 6.0, 3.0, 5.0, 4.0],
    }

    full = compute_correlation_payload(signals=signals, sample_step=1)
    stepped = compute_correlation_payload(signals=signals, sample_step=2)

    assert full["sample_length"] == 8
    assert stepped["sample_length"] == 4
    expected = np.corrcoef(np.array([signals["a"][::2], signals["b"][::2]]))
    assert np.allclose(stepped["pearson_matrix"], expected)
    assert not np.allclose(stepped["pearson_matrix"], full["pearson_matrix"])


def test_marginal_contribution_test_rejects_pool_of_only_empty_signals():
    result = marginal_contribution_test(
        new_signal=[1.0, 2.0, 3.0],
        existing_signals={"a": [], "b": np.array([])},
        method="ic_weighted",
        min_uplift=0.2,
    )

    assert result["reason"] == "invalid_existing_pool"
    assert result["passed"] is False
    assert result["uplift"] == 0.0
    assert result["min_uplift"] == 0.2
    assert result["method"] == "ic_weighted"
    assert result["returns_used"] is False


def test_marginal_contribution_test_reports_returns_used_for_invalid_pool():
    result = marginal_contribution_test(
        new_signal=[1.0, 2.0, 3.0],
        existing_signals={"a": []},
        returns=[0.1, 0.2, 0.3],
    )

    assert result["reason"] == "invalid_existing_pool"
    assert result["returns_used"] is True


def test_evaluate_marginal_alpha_unknown_alpha_raises(tmp_path: Path):
    tracker = ExperimentTracker(base_dir=tmp_path)
    _log(tracker, "r1", "known", np.array([1.0, 2.0, 3.0, 4.0]))

    with pytest.raises(ValueError, match="Unknown alpha_id 'missing'"):
        evaluate_marginal_alpha(alpha_id="missing", base_dir=str(tmp_path))


def test_evaluate_marginal_alpha_with_only_candidate_passes_as_empty_pool(tmp_path: Path):
    tracker = ExperimentTracker(base_dir=tmp_path)
    _log(tracker, "r1", "solo", np.array([1.0, 2.0, 3.0, 4.0]))

    result = evaluate_marginal_alpha(alpha_id="solo", base_dir=str(tmp_path))

    assert result["alpha_id"] == "solo"
    assert result["reason"] == "no_existing_pool"
    assert result["passed"] is True


def test_optimize_pool_weights_single_alpha_gets_full_weight(tmp_path: Path):
    result = optimize_pool_weights(
        base_dir=str(tmp_path / "empty"),
        method="ridge",
        signals={"only": [1.0, 3.0, 2.0, 5.0]},
    )

    assert result.alpha_ids == ("only",)
    assert result.weights == {"only": 1.0}
    assert result.diagnostics == {"strategy": "single_alpha", "sample_length": 4}
    assert result.returns_used is False


def test_optimize_pool_weights_ridge_without_returns_regresses_on_mean_signal(tmp_path: Path):
    signals = {
        "a": [1.0, 2.0, 4.0, 3.0, 6.0, 5.0],
        "b": [2.0, 1.0, 3.0, 5.0, 4.0, 7.0],
    }

    result = optimize_pool_weights(
        base_dir=str(tmp_path / "empty"),
        method="ridge",
        signals=signals,
        ridge_alpha=0.5,
    )

    data = _zscore_rows(np.array([signals["a"], signals["b"]], dtype=np.float64))
    target = np.nanmean(data, axis=0)
    raw = np.linalg.solve(data @ data.T + 0.5 * np.eye(2), data @ target)
    expected = raw / np.sum(np.abs(raw))
    assert result.returns_used is False
    assert result.diagnostics["strategy"] == "ridge"
    assert [result.weights["a"], result.weights["b"]] == pytest.approx(expected.tolist())
    assert sum(abs(v) for v in result.weights.values()) == pytest.approx(1.0)


def test_mean_variance_with_single_return_sample_falls_back_to_unit_expected_return():
    rng = np.random.default_rng(7)
    data = rng.normal(size=(3, 12))

    with_short_returns = _mean_variance(data, np.array([0.5]))
    without_returns = _mean_variance(data, None)

    assert np.allclose(with_short_returns, without_returns)
    assert np.all(np.isfinite(with_short_returns))


def test_pool_metric_flat_pnl_scores_zero_sharpe():
    data = np.zeros((2, 6), dtype=np.float64)
    weights = np.array([0.5, 0.5])
    returns = np.array([0.01, -0.02, 0.03, 0.01, 0.02, -0.01])

    metric, name = _pool_metric(data, weights, returns)

    assert (metric, name) == (0.0, "pool_sharpe")


def test_pool_metric_nonflat_pnl_scores_annualised_sharpe():
    data = np.array([[1.0, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0]])
    weights = np.array([0.5, 0.5])
    returns = np.array([0.01, 0.02, -0.01, 0.03])

    metric, name = _pool_metric(data, weights, returns)

    pnl = np.array([1.0, 2.0, 3.0, 4.0]) * returns
    assert name == "pool_sharpe"
    assert metric == pytest.approx(np.mean(pnl) / np.std(pnl) * np.sqrt(252.0))


def test_marginal_contribution_test_flat_pool_with_returns_has_zero_uplift():
    result = marginal_contribution_test(
        new_signal=[0.0, 0.0, 0.0, 0.0, 0.0],
        existing_signals={"a": [0.0, 0.0, 0.0, 0.0, 0.0], "b": [0.0, 0.0, 0.0, 0.0, 0.0]},
        returns=[0.01, 0.02, -0.01, 0.03, 0.0],
    )

    assert result["metric_name"] == "pool_sharpe"
    assert result["baseline_metric"] == 0.0
    assert result["candidate_metric"] == 0.0
    assert result["uplift"] == 0.0
    assert result["passed"] is False


def _build_apply_fixture(tmp_path: Path) -> tuple[ExperimentTracker, dict[str, Path]]:
    tracker = ExperimentTracker(base_dir=tmp_path)
    dirs = {
        "a": _log(tracker, "ra", "a", np.array([1.0, 2.0, 3.0, 4.0, 5.0])),
        "b": _log(tracker, "rb", "b", np.array([5.0, 3.0, 4.0, 2.0, 1.0])),
        "nosignal": _log(tracker, "rn", "nosignal", None),
    }
    return tracker, dirs


def test_recompute_pool_correlations_apply_leaves_runs_outside_the_pool_untouched(tmp_path: Path):
    _, dirs = _build_apply_fixture(tmp_path)
    before = (dirs["nosignal"] / "scorecard.json").read_text()

    result = recompute_pool_correlations(base_dir=str(tmp_path), apply=True)

    assert result["alpha_ids"] == ["a", "b"]
    assert sorted(result["updated_scorecards"]) == ["ra", "rb"]
    assert (dirs["nosignal"] / "scorecard.json").read_text() == before
    written = json.loads((dirs["a"] / "scorecard.json").read_text())
    assert written["correlation_pool_max"] == pytest.approx(result["correlation_pool_max"]["a"])


def test_recompute_pool_correlations_apply_skips_run_whose_scorecard_vanished(tmp_path: Path):
    _, dirs = _build_apply_fixture(tmp_path)
    (dirs["a"] / "scorecard.json").unlink()

    result = recompute_pool_correlations(base_dir=str(tmp_path), apply=True)

    assert result["updated_scorecards"] == ["rb"]
    assert not (dirs["a"] / "scorecard.json").exists()


@pytest.mark.parametrize("breakage", ["invalid_json", "scorecard_is_directory"])
def test_recompute_pool_correlations_apply_survives_unreadable_scorecard(tmp_path: Path, breakage: str):
    _, dirs = _build_apply_fixture(tmp_path)
    broken = dirs["a"] / "scorecard.json"
    broken.unlink()
    if breakage == "invalid_json":
        broken.write_text("{not json")
    else:
        broken.mkdir()

    result = recompute_pool_correlations(base_dir=str(tmp_path), apply=True)

    assert result["updated_scorecards"] == ["rb"]
    assert result["correlation_pool_max"].keys() == {"a", "b"}
    if breakage == "invalid_json":
        assert broken.read_text() == "{not json"


def test_recompute_pool_correlations_without_apply_writes_nothing(tmp_path: Path):
    _, dirs = _build_apply_fixture(tmp_path)

    result = recompute_pool_correlations(base_dir=str(tmp_path), apply=False)

    assert result["applied"] is False
    assert result["updated_scorecards"] == []
    assert "correlation_pool_max" not in json.loads((dirs["a"] / "scorecard.json").read_text())


def test_load_pool_signals_skips_stray_files_and_unreadable_runs(tmp_path: Path):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "stray.txt").write_text("not a run")

    (runs / "no_meta").mkdir()
    (runs / "no_meta" / "scorecard.json").write_text(json.dumps({"signals": [1.0]}))

    (runs / "no_scorecard").mkdir()
    (runs / "no_scorecard" / "meta.json").write_text(json.dumps({"alpha_id": "ghost"}))

    (runs / "bad_json").mkdir()
    (runs / "bad_json" / "meta.json").write_text("{broken")
    (runs / "bad_json" / "scorecard.json").write_text(json.dumps({"signals": [1.0]}))

    (runs / "bad_value").mkdir()
    (runs / "bad_value" / "meta.json").write_text(json.dumps({"alpha_id": "bad_value"}))
    (runs / "bad_value" / "scorecard.json").write_text(json.dumps({"signals": ["x"]}))

    (runs / "meta_is_dir").mkdir()
    (runs / "meta_is_dir" / "meta.json").mkdir()
    (runs / "meta_is_dir" / "scorecard.json").write_text(json.dumps({"signals": [1.0]}))

    (runs / "ok").mkdir()
    (runs / "ok" / "meta.json").write_text(json.dumps({"alpha_id": "good"}))
    (runs / "ok" / "scorecard.json").write_text(json.dumps({"signals": [1, 2.5]}))

    assert load_pool_signals_from_experiments(tmp_path) == {"good": [1.0, 2.5]}
