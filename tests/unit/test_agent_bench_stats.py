"""Contract and property tests for the HTB paired statistics (agent_bench/stats.py)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("htb_stats", ROOT / "agent_bench" / "stats.py")
stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stats)


def _rows(cond: str, per_task: dict[str, list[float]]) -> list[dict]:
    return [{"cond": cond, "task": t, "auto": v} for t, vs in per_task.items() for v in vs]


def test_the_same_six_of_eight_tasks_solved_is_eight_ties():
    rows = [{"arm": arm, "task": str(i), "solved": i < 6} for arm in "AB" for i in range(8)]
    result = stats.paired(rows, "A", "B")
    assert result["mean_a"] == result["mean_b"] == 0.75
    assert (result["wins"], result["ties"], result["losses"]) == (0, 8, 0)
    assert result["sign_p"] == 1 and result["effect"] == 0
    assert result["ci"] is None


def test_repeating_an_easy_task_cannot_change_its_weight():
    a = {"easy": [1, 1, 1], "hard": [0]}
    b = {"easy": [1, 1, 1], "hard": [1]}
    rows = _rows("A", a) + _rows("B", b)
    result = stats.paired(rows, "A", "B", stats.auto_score)
    assert result["mean_a"] == 0.5 and result["mean_b"] == 1
    assert result["effect"] == 0.5
    assert result["wins"] == result["ties"] == 1 and result["losses"] == 0
    assert result == stats.paired(rows, "A", "B", stats.auto_score)


@pytest.mark.parametrize("other", [{"name": [1]}, {"task": [1, 1]}, {}, {"task": [float("nan")]}])
def test_missing_or_unbalanced_runs_cannot_disappear_from_the_report(other):
    with pytest.raises(ValueError):
        stats.paired(_rows("A", {"task": [1]}) + _rows("B", other), "A", "B", stats.auto_score)


@pytest.mark.parametrize("invalid", [{}, {"solved": "false"}, {"solved": False, "infrastructure": True}])
def test_a_missing_verdict_is_not_a_model_loss(invalid):
    with pytest.raises(ValueError):
        stats.solved(invalid)


def test_solved_requires_full_hidden_and_regression_parts():
    assert stats.solved({"parts": {"hidden": 5.0, "regression": 1.0}}) == 1.0
    assert stats.solved({"parts": {"hidden": 4.999, "regression": 1.0}}) == 0.0
    assert stats.solved({"parts": {"hidden": 5.0, "regression": 0.0}}) == 0.0


score = st.floats(min_value=0, max_value=8, allow_nan=False)
pairs = st.lists(st.tuples(score, score), min_size=1, max_size=4)
tables = st.dictionaries(st.sampled_from([f"t{i}" for i in range(8)]), pairs, min_size=2)


@settings(max_examples=40, deadline=None)
@given(tables)
def test_swapping_conditions_negates_the_effect(table):
    rows = [
        {"task": task, "cond": cond, "auto": value}
        for task, runs in table.items()
        for pair in runs
        for cond, value in zip("AB", pair, strict=True)
    ]
    ab = stats.paired(rows, "A", "B", stats.auto_score, n_boot=200)
    ba = stats.paired(rows, "B", "A", stats.auto_score, n_boot=200)
    assert abs(ab["effect"] + ba["effect"]) < 1e-9
    assert ab["wins"] == ba["losses"] and ab["ties"] == ba["ties"]


@settings(max_examples=40, deadline=None)
@given(st.lists(st.floats(min_value=-5, max_value=5, allow_nan=False), max_size=30))
def test_sign_test_is_a_probability_and_symmetric(diffs):
    p = stats.sign_test(diffs)
    assert 0.0 <= p <= 1.0
    assert p == stats.sign_test([-d for d in diffs])


def test_score_cli_reads_htb_map_and_two_arm_lists(tmp_path, capsys):
    scores = tmp_path / "scores.json"
    scores.write_text(
        json.dumps({"a": {"cond": "A", "task": "t", "auto": 6}, "b": {"cond": "B", "task": "t", "auto": 5}})
    )
    assert stats.main(["A", "B", str(scores), "--metric", "auto"]) == 0
    assert json.loads(capsys.readouterr().out)["effect"] == -1
    paths = []
    for arm in "AB":
        path = tmp_path / f"{arm}.json"
        path.write_text(json.dumps([{"id": arm, "task": "t", "arm": arm, "solved": arm == "B"}]))
        paths.append(str(path))
    assert stats.main(["A", "B", *paths]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["wins"] == 1 and result["ci"] is None and result["sign_p"] == 1
    with pytest.raises(SystemExit) as exc:
        stats.main(["A", "B", *paths, *paths])
    assert exc.value.code == 2


def test_sign_test_counts_only_tasks_with_a_difference():
    assert stats.sign_test([1.0] * 6 + [0.0] * 50) == pytest.approx(2 / 64)
