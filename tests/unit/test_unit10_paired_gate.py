"""Statistics and decisions of the paired performance gate, on synthetic replicate data."""

from __future__ import annotations

import json
import math
import random
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[2] / "scripts" / "roadmap"))

import unit10_paired_gate as gate
import unit10_paired_stats as stats
import unit10_paired_worker as worker


def _replicates(change: float, noise: float, count: int, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    return [math.log1p(change) + rng.gauss(0, noise) for _ in range(count)]


def test_interval_of_constant_replicates_has_no_width() -> None:
    result = stats.interval([math.log(1.02)] * 10)

    assert result.estimate == pytest.approx(0.02)
    assert result.half_width == pytest.approx(0.0, abs=1e-12)


def test_interval_matches_the_trimmed_mean_formula() -> None:
    result = stats.interval([0.01, 0.02, 0.03, 0.04, 0.05])

    half = 4.30265273 * math.sqrt(0.0004 / 4) * math.sqrt(4) / math.sqrt(3 * 2)
    assert result.estimate == pytest.approx(math.expm1(0.03))
    assert result.high == pytest.approx(math.expm1(0.03 + half))
    assert result.low == pytest.approx(math.expm1(0.03 - half))


def test_interval_ignores_the_trimmed_extremes() -> None:
    clean = stats.interval([0.0, 0.001, -0.001, 0.002, -0.002, 0.0, 0.001, -0.001, 0.0, 0.0])
    spiked = stats.interval([0.0, 0.001, -0.001, 0.002, -0.002, 0.0, 0.001, -0.001, 0.9, 0.0])

    assert spiked.estimate == pytest.approx(clean.estimate, abs=5e-4)
    assert not stats.is_regression(spiked)


@pytest.mark.parametrize("values", [[0.0] * 2, [0.0, float("nan"), 0.0, 0.0, 0.0]])
def test_interval_rejects_unusable_replicates(values: list[float]) -> None:
    with pytest.raises(ValueError, match="replicate"):
        stats.interval(values)


@pytest.mark.parametrize("baseline,candidate", [(0, 1), (1, 0), (1, float("inf"))])
def test_pair_value_rejects_impossible_times(baseline: float, candidate: float) -> None:
    with pytest.raises(ValueError, match="invalid block times"):
        stats.pair_value(baseline, candidate)


def test_pair_value_is_the_log_ratio_and_median_takes_the_middle() -> None:
    assert stats.pair_value(100, 101) == pytest.approx(math.log(1.01))
    assert stats.median([3.0, 1.0, 2.0]) == 2.0
    assert stats.median([4.0, 1.0, 2.0, 3.0]) == 2.5
    with pytest.raises(ValueError, match="no values"):
        stats.median([])


def test_decision_fails_closed_when_the_interval_reaches_past_the_tolerance() -> None:
    assert not stats.is_regression(stats.Interval(0.0, -0.005, 0.01))
    assert stats.is_regression(stats.Interval(0.0, -0.005, 0.0100001))


def test_quiet_identical_code_passes_and_a_two_percent_slowdown_fails() -> None:
    identical = stats.performance(stats.disjoint_groups(_replicates(0.0, 0.002, 200), 10))
    slower = stats.performance(stats.disjoint_groups(_replicates(0.02, 0.002, 200), 10))

    assert (identical.comparisons, identical.flagged) == (20, 0)
    assert slower.flagged == 20
    assert slower.median_estimate == pytest.approx(0.02, abs=0.002)
    assert identical.median_half_width < 0.003
    assert identical.max_half_width >= identical.median_half_width


def test_noisy_identical_code_is_reported_as_false_alarms() -> None:
    result = stats.performance(stats.disjoint_groups(_replicates(0.0, 0.05, 200), 10))

    assert result.flagged > 10
    assert result.median_half_width > stats.TOLERANCE


def test_smallest_detectable_grows_with_the_noise() -> None:
    quiet = stats.smallest_detectable(stats.disjoint_groups(_replicates(0.0, 0.002, 200), 10))
    noisy = stats.smallest_detectable(stats.disjoint_groups(_replicates(0.0, 0.02, 200), 10))

    assert 0 < quiet < 0.005 < noisy
    with pytest.raises(ValueError, match="at least two"):
        stats.smallest_detectable([_replicates(0.0, 0.002, 10)])


def test_weaker_rule_and_replicate_spread() -> None:
    quiet = _replicates(0.0, 0.002, 200)
    slower = _replicates(0.02, 0.002, 200)

    assert stats.changes(stats.disjoint_groups(slower, 10)) == 20
    assert stats.changes(stats.disjoint_groups(quiet, 10)) <= 3
    assert stats.replicate_spread(quiet) == pytest.approx(0.002, rel=0.3)


def test_disjoint_groups_drop_the_remainder_and_empty_input_is_refused() -> None:
    assert stats.disjoint_groups([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4]]
    with pytest.raises(ValueError, match="positive"):
        stats.disjoint_groups([1], 0)
    with pytest.raises(ValueError, match="no comparisons"):
        stats.performance([])


def test_each_round_holds_one_adjacent_pair_per_level_in_random_order() -> None:
    rounds = [gate.paired_blocks(random.Random(seed), 3) for seed in range(40)]

    for blocks in rounds:
        assert sorted(level for level, _ in blocks) == [0, 1, 2]
        assert all(sorted(order) == [False, True] for _, order in blocks)
    assert {tuple(order) for blocks in rounds for _, order in blocks} == {(False, True), (True, False)}
    assert len({tuple(level for level, _ in blocks) for blocks in rounds}) == 6


def test_injected_slowdown_is_extra_operations_when_they_are_whole() -> None:
    sizes: list[int] = []

    def run(k: int) -> int:
        sizes.append(k)
        return 1000 * k

    assert worker.timed_block(run, 200, 0.01) == 202_000
    assert worker.timed_block(run, 200, 0.0) == 200_000
    assert sizes == [202, 200]


def test_injected_slowdown_waits_when_one_percent_is_less_than_an_operation() -> None:
    sizes: list[int] = []

    def run(k: int) -> int:
        sizes.append(k)
        return 2_000_000

    elapsed = worker.timed_block(run, 3, 0.05)

    assert sizes == [3]
    assert elapsed >= 2_100_000


def _write_replicate(directory: Path, number: int, value: float, levels: list[float]) -> None:
    cases = {"case.one": {"values": [value + level / 100 for level in levels]}}
    data = {"levels": levels, "cases": cases, "errors": {}}
    (directory / f"replicate_{number:04d}.json").write_text(json.dumps(data), encoding="utf-8")


def test_report_counts_false_alarms_and_catches(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for number, value in enumerate(_replicates(0.0, 0.001, 20)):
        _write_replicate(tmp_path, number, value, [0.0, 5.0])

    assert gate.main(["report", "--data", str(tmp_path), "--group", "5"]) == 0

    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("case.one"))
    assert [cell.strip() for cell in row.split("|")][1:3] == ["4", "0"]
    assert "| 4/4 |" in row


@pytest.mark.parametrize("levels", [[], [1.0]])
def test_report_refuses_missing_data_or_a_missing_identical_level(tmp_path: Path, levels: list[float]) -> None:
    for number in range(10 if levels else 0):
        _write_replicate(tmp_path, number, 0.0, levels)

    assert gate.main(["report", "--data", str(tmp_path), "--group", "5"]) == 1


def test_report_refuses_replicates_with_different_levels(tmp_path: Path) -> None:
    _write_replicate(tmp_path, 0, 0.0, [0.0])
    _write_replicate(tmp_path, 1, 0.0, [0.0, 1.0])

    with pytest.raises(ValueError, match="different levels"):
        gate.load([tmp_path])


@pytest.mark.parametrize(
    "change,errors,expected",
    [(0.0, {}, 0), (0.03, {}, 1), (0.0, {"gate.risk_evaluate": "RuntimeError: broken"}, 1)],
)
def test_compare_exit_code(
    monkeypatch: pytest.MonkeyPatch, change: float, errors: dict[str, str], expected: int
) -> None:
    def fake(args: object, seed: int, levels: list[float]) -> dict:
        cases = {} if errors else {"gate.risk_evaluate": {"values": [math.log1p(change)]}}
        return {"cases": cases, "errors": errors}

    monkeypatch.setattr(gate, "replicate", fake)
    monkeypatch.setattr(gate.os, "sched_setaffinity", lambda *_: None)

    assert gate.main(["compare", "--cases", "gate.risk_evaluate", "--replicates", "5"]) == expected


def test_collect_writes_each_replicate_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seeds: list[int] = []

    def fake(args: object, seed: int, levels: list[float]) -> dict:
        seeds.append(seed)
        return {"seed": seed, "cases": {}, "errors": {}}

    monkeypatch.setattr(gate, "replicate", fake)
    monkeypatch.setattr(gate.os, "sched_setaffinity", lambda *_: None)
    arguments = ["collect", "--replicates", "2", "--out", str(tmp_path), "--seed", "5"]

    assert gate.main(arguments) == 0
    assert gate.main(arguments) == 0

    assert seeds == [5, 6]
    assert json.loads((tmp_path / "replicate_0001.json").read_text())["levels"] == [0.0, 1.0, 2.0, 5.0]


def test_every_benchmark_of_the_committed_suites_has_a_case() -> None:
    names = set(gate.CASES)
    committed = {
        "hotpath.scale_book_pair_stats",
        "hotpath.normalize_bidask",
        "hotpath.position_update",
        "fast_gate.check_pass",
        "fast_gate.check_reject_price",
        "fast_gate.check_reject_qty",
        "fast_gate.check_kill_switch",
        "fast_gate.check_order_numba_direct",
        "fast_gate.batch_100",
        "fast_gate.batch_1000",
    }

    assert committed <= names
    assert len(names) == 46
