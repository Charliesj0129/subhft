"""A rerun (ADR-009) is not an alpha's latest run, and its scorecard is not promotable.

A rerun repeats a sealed run to check it. It is newer than the run it repeats, so everything
that picks "the latest run of an alpha" by timestamp would land on it: promotion would attach
a ``gate_d`` event to a run id that has no ``gate_c`` event, or kill the alpha on it.
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hft_platform.alpha import promotion
from hft_platform.alpha.evidence import (
    LEDGER_RELPATH,
    EvidenceWriter,
    RunMode,
    rerun_link,
    rerun_refusal,
    stamp_rerun_link,
)
from hft_platform.alpha.experiments import ExperimentRun, ExperimentTracker
from hft_platform.alpha.promotion import PromotionConfig, PromotionError, promote_alpha

_ORIGINAL_AT = "2026-11-01T00:00:00+00:00"
_RERUN_AT = "2026-11-02T00:00:00+00:00"


def _log(
    tracker: ExperimentTracker,
    run_id: str,
    *,
    alpha_id: str = "a1",
    at: str,
    reproduces: str | None = None,
    value: float = 1.0,
) -> Path:
    """Log one run with a fixed timestamp; ``reproduces`` makes it a rerun the way a governed stamp records it."""
    stamp: dict[str, Any] = {"git_commit": "c0ffee", "git_dirty": False}
    stamp["invocation"] = {"argv": [], "config": {"alpha_id": alpha_id, "reproduces": reproduces}, "engine": None}
    meta_path = tracker.log_run(
        run_id=run_id,
        alpha_id=alpha_id,
        config_hash="h",
        data_paths=[],
        metrics={"sharpe_oos": value},
        gate_status={},
        scorecard_payload={"sharpe_oos": value},
        backtest_report_payload={},
        signals=np.full(4, value),
        equity=np.full(4, value),
        run_stamp=stamp,
    )
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["timestamp"] = at
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta_path.parent


@pytest.fixture
def tracker(tmp_path: Path) -> ExperimentTracker:
    """An original run and a newer rerun of it, for one alpha."""
    tracker = ExperimentTracker(base_dir=tmp_path / "ev")
    _log(tracker, "orig", at=_ORIGINAL_AT, value=1.0)
    _log(tracker, "again", at=_RERUN_AT, reproduces="orig", value=2.0)
    return tracker


# --- the run record ----------------------------------------------------------------------------


def test_experiment_run_reproduces_reads_the_link_its_stamp_recorded(tracker: ExperimentTracker) -> None:
    by_id = {run.run_id: run for run in tracker.list_runs(include_reruns=True)}
    assert by_id["again"].reproduces == "orig"
    assert by_id["orig"].reproduces is None


@pytest.mark.parametrize(
    "stamp",
    [{}, {"invocation": None}, {"invocation": {"config": None}}, {"invocation": {"config": {"reproduces": ""}}}],
)
def test_experiment_run_without_a_recorded_link_is_a_run_of_its_own(stamp: dict[str, Any]) -> None:
    run = ExperimentRun(
        run_id="r",
        alpha_id="a1",
        config_hash="h",
        timestamp=_ORIGINAL_AT,
        data_paths=(),
        metrics={},
        gate_status={},
        scorecard_path="",
        backtest_report_path="",
        run_stamp=stamp,
    )
    assert run.reproduces is None


# --- listing -----------------------------------------------------------------------------------


def test_list_runs_leaves_a_rerun_out_although_it_is_the_newest(tracker: ExperimentTracker) -> None:
    assert [run.run_id for run in tracker.list_runs()] == ["orig"]
    assert [run.run_id for run in tracker.list_runs(alpha_id="a1")] == ["orig"]


def test_list_runs_includes_reruns_when_asked_newest_first(tracker: ExperimentTracker) -> None:
    assert [run.run_id for run in tracker.list_runs(include_reruns=True)] == ["again", "orig"]


def test_latest_signals_and_equity_come_from_the_original_not_its_newer_rerun(tracker: ExperimentTracker) -> None:
    assert tracker.latest_signals_by_alpha()["a1"].tolist() == [1.0] * 4
    assert tracker.latest_equity_by_alpha()["a1"].tolist() == [1.0] * 4


def test_best_by_metric_does_not_rank_a_rerun(tracker: ExperimentTracker) -> None:
    assert [row["run_id"] for row in tracker.best_by_metric("sharpe_oos")] == ["orig"]


def test_compare_still_finds_a_rerun_named_by_its_run_id(tracker: ExperimentTracker) -> None:
    assert [row["run_id"] for row in tracker.compare(["again", "orig"])] == ["again", "orig"]


# --- promotion ---------------------------------------------------------------------------------


def test_promotion_resolves_the_latest_scorecard_to_the_original_run(tracker: ExperimentTracker) -> None:
    latest = promotion._latest_scorecard_from_runs(tracker.base_dir.parent, "a1", "ev")
    assert latest == tracker.runs_dir / "orig" / "scorecard.json"


def test_promotion_finds_no_latest_scorecard_for_an_alpha_that_only_has_a_rerun(tmp_path: Path) -> None:
    tracker = ExperimentTracker(base_dir=tmp_path / "ev")
    _log(tracker, "again", at=_RERUN_AT, reproduces="orig")
    assert promotion._latest_scorecard_from_runs(tmp_path, "a1", "ev") is None


def _seal(root: Path, run_id: str, *, reproduces: str | None = None) -> Path:
    extra: dict[str, Any] = {"run_id": run_id}
    if reproduces:
        extra["reproduces"] = reproduces
    EvidenceWriter(root).seal(root / "runs" / run_id, alpha_id="a1", mode=RunMode.GOVERNED, extra=extra)
    return root / "runs" / run_id / "scorecard.json"


def test_rerun_link_is_the_run_a_sealed_directory_repeats(tracker: ExperimentTracker) -> None:
    root = tracker.base_dir
    assert rerun_link(root / "runs" / "again") is None  # not sealed yet
    _seal(root, "orig")
    _seal(root, "again", reproduces="orig")
    assert rerun_link(root / "runs" / "again") == "orig"
    assert rerun_link(root / "runs" / "orig") is None


@pytest.mark.parametrize("content", ["{not json", "[]"])
def test_rerun_link_of_an_unreadable_manifest_raises_instead_of_saying_not_a_rerun(
    tmp_path: Path, content: str
) -> None:
    (tmp_path / "manifest.json").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="evidence manifest"):
        rerun_link(tmp_path)


def test_rerun_link_reads_the_sealed_stamp_when_the_manifest_carries_no_link(tracker: ExperimentTracker) -> None:
    """The manifest's copy of the link is covered by no hash; the stamp's copy is covered by the manifest."""
    root = tracker.base_dir
    _seal(root, "again")  # sealed without the manifest link, as if it had been taken out
    assert "reproduces" not in json.loads((root / "runs" / "again" / "manifest.json").read_text(encoding="utf-8"))
    assert rerun_link(root / "runs" / "again") == "orig"


def test_rerun_link_of_a_sealed_directory_without_a_run_meta_is_none(tmp_path: Path) -> None:
    directory = tmp_path / "validations" / "a1" / "v1"
    directory.mkdir(parents=True)
    (directory / "scorecard.json").write_text("{}", encoding="utf-8")
    EvidenceWriter(tmp_path).seal(directory, alpha_id="a1", mode=RunMode.GOVERNED)
    assert rerun_link(directory) is None


@pytest.mark.parametrize("content", ["{not json", "[]"])
def test_rerun_link_of_an_unreadable_sealed_meta_raises_instead_of_saying_not_a_rerun(
    tracker: ExperimentTracker, content: str
) -> None:
    root = tracker.base_dir
    _seal(root, "again")
    (root / "runs" / "again" / "meta.json").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="sealed run meta"):
        rerun_link(root / "runs" / "again")


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ({"invocation": {"config": {"reproduces": "orig"}}}, "orig"),
        ({"invocation": {"config": {"reproduces": None}}}, None),
        ({"invocation": {"config": []}}, None),
        ({"invocation": "x"}, None),
        ({}, None),
        (None, None),
        ("not a stamp", None),
    ],
)
def test_stamp_rerun_link_reads_only_a_recorded_link(stamp: Any, expected: str | None) -> None:
    assert stamp_rerun_link(stamp) == expected


def test_rerun_refusal_passes_an_original_and_an_unsealed_scorecard(tracker: ExperimentTracker) -> None:
    root = tracker.base_dir
    unsealed = root / "runs" / "orig" / "scorecard.json"
    assert rerun_refusal(unsealed) is None
    assert rerun_refusal(_seal(root, "orig")) is None


def test_rerun_refusal_names_the_run_to_promote_instead(tracker: ExperimentTracker) -> None:
    scorecard = _seal(tracker.base_dir, "again", reproduces="orig")
    refusal = rerun_refusal(scorecard)
    assert refusal is not None
    assert "belongs to a rerun of run 'orig'" in refusal
    assert "Promote the run it repeats" in refusal


def test_rerun_refusal_refuses_a_manifest_it_cannot_read(tracker: ExperimentTracker) -> None:
    run_dir = tracker.runs_dir / "again"
    (run_dir / "manifest.json").write_text("{not json", encoding="utf-8")
    refusal = rerun_refusal(run_dir / "scorecard.json")
    assert refusal is not None
    assert "cannot be read" in refusal


@pytest.mark.parametrize("run_mode", ["exploratory", "governed"])
@pytest.mark.parametrize("manifest_link", ["orig", None], ids=["link_in_manifest", "link_only_in_sealed_stamp"])
def test_promote_alpha_refuses_a_reruns_scorecard_before_it_writes_anything(
    tracker: ExperimentTracker, tmp_path: Path, run_mode: str, manifest_link: str | None
) -> None:
    root = tracker.base_dir
    _seal(root, "orig")
    scorecard = _seal(root, "again", reproduces=manifest_link)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    config = PromotionConfig(
        alpha_id="a1",
        owner="tester",
        project_root=str(tmp_path),
        experiments_dir="ev",
        scorecard_path=str(scorecard),
        run_mode=run_mode,
        validation_profile=types.SimpleNamespace(name="vm_ul6_strict_v2", is_strict=True),
    )
    with pytest.raises(PromotionError, match="a rerun is not new evidence"):
        promote_alpha(config)
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == before
    assert not (root / LEDGER_RELPATH).exists()
    assert not (root / "promotions").exists()
