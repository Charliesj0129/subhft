"""Evidence reproducibility: ``research.registry.reproduce`` and ``evidence verify|compare|reproduce``."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from hft_platform.alpha._validation_profile import ValidationProfile
from hft_platform.alpha._validation_types import ValidationConfig
from hft_platform.alpha.evidence import EVIDENCE_ROOT_ENV, EvidenceWriter, GovernedRunRefused, RunMode
from hft_platform.alpha.paths import repo_root
from hft_platform.alpha.provenance import config_record, invocation_record
from research.registry import reproduce, status_cli

COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40


# --- builders --------------------------------------------------------------------------------------------------


# The engine settings a maker run records: what it was given, and the trading days it ran.
_ENGINE: dict[str, Any] = {"queue": "pp3", "days": ["2026-10-01", "2026-10-02"]}
_PROFILE = ValidationProfile(name="strict_profile", is_strict=True)


def _config(root: Path, project: Path, **fields: Any) -> ValidationConfig:
    """The config a governed run would have recorded: project and evidence root as the rerun will rebuild them."""
    return ValidationConfig(
        alpha_id="alpha_x",
        data_paths=["d.npz"],
        project_root=str(project),
        experiments_dir=str(root),
        run_mode="governed",
        **fields,
    )


def _stamp(config: ValidationConfig, **overrides: Any) -> dict[str, Any]:
    stamp: dict[str, Any] = {
        "schema": "run_stamp.v1",
        "mode": "governed",
        "git_commit": COMMIT,
        "git_dirty": False,
        "modules_sha256": "m" * 64,
        "modules": {},
        "datasets": {"d.npz": "h" * 64},
        "config_hash": "cfg1",
        "profile": "strict_profile",
        "verdict_rules_version": "v1",
        "engine_versions": {"python": "3.12.0", "numpy": "2.0.0"},
        "protocol_sha256": "p" * 64,
        "calibration": "cal-1",
        "lock_sha256": "l" * 64,
        "invocation": invocation_record(config, engine=dict(_ENGINE)),
        "data_reads": None,
    }
    stamp.update(overrides)
    return stamp


def _report(run_id: str, sharpe: float = 1.5) -> dict[str, Any]:
    return {
        "gate": "Gate C",
        "passed": True,
        "details": {
            "run_id": run_id,
            "scorecard_path": f"/evidence/runs/{run_id}/scorecard.json",
            "experiment_meta_path": f"/evidence/runs/{run_id}/meta.json",
            "holdout_access": {"recorded": True, "prior_reads": 0},
            "sharpe_oos": sharpe,
            "trades": [1, 2],
        },
    }


def _scorecard(sharpe: float = 1.5, pool_max: float = 0.2) -> dict[str, Any]:
    return {"sharpe_oos": sharpe, "correlation_pool_max": pool_max, "regime_sharpe": {"calm": 1.0}}


def _write_run(
    root: Path,
    run_id: str,
    *,
    stamp: dict[str, Any],
    report: dict[str, Any] | None = None,
    scorecard: dict[str, Any] | None = None,
    arrays: dict[str, list[float]] | None = None,
    seal: bool = True,
) -> Path:
    directory = root / "runs" / run_id
    directory.mkdir(parents=True)
    meta = {"alpha_id": "alpha_x", "run_id": run_id, "run_stamp": stamp}
    (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (directory / "backtest_report.json").write_text(json.dumps(report or _report(run_id)), encoding="utf-8")
    (directory / "scorecard.json").write_text(json.dumps(scorecard or _scorecard()), encoding="utf-8")
    for name, values in (arrays or {}).items():
        np.save(directory / name, np.asarray(values, dtype=np.float64))
    if seal:
        EvidenceWriter(root).seal(directory, alpha_id="alpha_x", mode=RunMode.GOVERNED, extra={"run_id": run_id})
    return directory


def _sealed(
    run_id: str = "r",
    *,
    report: dict[str, Any] | None = None,
    scorecard: dict[str, Any] | None = None,
    arrays: dict[str, str] | None = None,
    stamp: dict[str, Any] | None = None,
) -> reproduce.SealedRun:
    """An in-memory run, for the comparison functions that never touch the disk."""
    return reproduce.SealedRun(
        run_id=run_id,
        directory=Path("."),
        alpha_id="alpha_x",
        stamp=stamp or {},
        report=report if report is not None else {},
        scorecard=scorecard if scorecard is not None else {},
        arrays=arrays or {},
    )


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "evidence"
    path.mkdir()
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(path))
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


def _git(commit: str | None, dirty: bool | None) -> Callable[[Path], tuple[str | None, bool | None]]:
    return lambda _path: (commit, dirty)


class _Rerun:
    """A fake ``runner``: seals the rerun the way a governed run does and returns its result."""

    def __init__(
        self,
        root: Path,
        *,
        run_id: str | None = "rerun1",
        report: dict[str, Any] | None = None,
        scorecard: dict[str, Any] | None = None,
        stamp_overrides: dict[str, Any] | None = None,
        seal: bool = True,
    ) -> None:
        self.root = root
        self.run_id = run_id
        self.report = report
        self.scorecard = scorecard
        self.stamp_overrides = stamp_overrides or {}
        self.seal = seal
        self.configs: list[ValidationConfig] = []

    def __call__(self, config: ValidationConfig) -> SimpleNamespace:
        self.configs.append(config)
        if self.run_id:
            _write_run(
                self.root,
                self.run_id,
                stamp=_stamp(config, **self.stamp_overrides),
                report=self.report or _report(self.run_id),
                scorecard=self.scorecard,
                seal=self.seal,
            )
        return SimpleNamespace(run_id=self.run_id)


def _original(root: Path, project: Path, **stamp_overrides: Any) -> ValidationConfig:
    config = _config(root, project)
    _write_run(root, "orig", stamp=_stamp(config, **stamp_overrides))
    return config


def _ledger(root: Path) -> list[dict[str, Any]]:
    return list(EvidenceWriter(root).read_reproductions())


# --- load_run --------------------------------------------------------------------------------------------------


def test_load_run_reads_a_sealed_run_and_hashes_its_arrays(root: Path, project: Path) -> None:
    config = _config(root, project)
    directory = _write_run(
        root, "r1", stamp=_stamp(config), arrays={"signals.npy": [1.0, 2.0], "equity.npy": [3.0, 4.0, 5.0]}
    )
    run = reproduce.load_run(root, "r1")
    assert run.run_id == "r1"
    assert run.alpha_id == "alpha_x"
    assert run.directory == directory
    assert run.stamp["git_commit"] == COMMIT
    assert run.report["details"]["sharpe_oos"] == 1.5
    assert run.scorecard["regime_sharpe"] == {"calm": 1.0}
    assert set(run.arrays) == {"signals.npy", "equity.npy"}
    assert run.arrays["signals.npy"] == hashlib.sha256((directory / "signals.npy").read_bytes()).hexdigest()


def test_load_run_refuses_an_unsealed_directory(root: Path, project: Path) -> None:
    _write_run(root, "r1", stamp=_stamp(_config(root, project)), seal=False)
    with pytest.raises(reproduce.ReproduceError, match="not sealed"):
        reproduce.load_run(root, "r1")


def test_load_run_refuses_a_file_changed_after_sealing_and_names_it(root: Path, project: Path) -> None:
    directory = _write_run(root, "r1", stamp=_stamp(_config(root, project)))
    (directory / "scorecard.json").write_text(json.dumps(_scorecard(sharpe=9.9)), encoding="utf-8")
    with pytest.raises(reproduce.ReproduceError, match="scorecard.json"):
        reproduce.load_run(root, "r1")


def test_load_run_refuses_a_file_added_after_sealing(root: Path, project: Path) -> None:
    directory = _write_run(root, "r1", stamp=_stamp(_config(root, project)))
    (directory / "extra.npy").write_bytes(b"x")
    with pytest.raises(reproduce.ReproduceError, match="extra.npy"):
        reproduce.load_run(root, "r1")


def test_load_run_refuses_a_manifest_that_is_not_json(root: Path, project: Path) -> None:
    directory = _write_run(root, "r1", stamp=_stamp(_config(root, project)), seal=False)
    (directory / "manifest.json").write_text("not json", encoding="utf-8")
    with pytest.raises(reproduce.ReproduceError, match="manifest.json"):
        reproduce.load_run(root, "r1")


def test_load_run_refuses_a_missing_run(root: Path) -> None:
    with pytest.raises(reproduce.ReproduceError, match="not found"):
        reproduce.load_run(root, "nope")


@pytest.mark.parametrize("run_id", ["", "..", "../x", "a/b"])
def test_load_run_refuses_a_run_id_that_is_a_path(root: Path, run_id: str) -> None:
    with pytest.raises(reproduce.ReproduceError, match="not a run id"):
        reproduce.load_run(root, run_id)


# --- input_identity --------------------------------------------------------------------------------------------


def test_input_identity_code_is_the_commit_and_module_digest_of_a_clean_tree() -> None:
    identity = reproduce.input_identity({"git_commit": COMMIT, "git_dirty": False, "modules_sha256": "mod"})
    assert identity["code"] == {"git_commit": COMMIT, "modules_sha256": "mod"}


@pytest.mark.parametrize(
    "stamp",
    [
        {"git_commit": COMMIT, "git_dirty": True},
        {"git_commit": COMMIT, "git_dirty": None},
        {"git_commit": COMMIT},
        {"git_commit": None, "git_dirty": False},
        {"git_dirty": False},
    ],
)
def test_input_identity_code_is_unrecorded_unless_the_tree_was_clean_on_a_known_commit(stamp: dict[str, Any]) -> None:
    assert reproduce.input_identity(stamp)["code"] is None


def test_input_identity_config_ignores_the_link_to_the_run_it_repeats(root: Path, project: Path) -> None:
    plain = reproduce.input_identity(_stamp(_config(root, project)))["config"]
    linked = reproduce.input_identity(_stamp(_config(root, project, reproduces="orig")))["config"]
    assert plain == linked
    assert plain["config_hash"] == "cfg1"
    assert plain["engine"] == _ENGINE


def test_input_identity_config_changes_with_any_other_config_field(root: Path, project: Path) -> None:
    base = reproduce.input_identity(_stamp(_config(root, project)))["config"]
    other = reproduce.input_identity(_stamp(_config(root, project, signal_threshold=0.9)))["config"]
    assert base["config"] != other["config"]


def test_input_identity_config_is_unrecorded_without_an_invocation(root: Path, project: Path) -> None:
    assert reproduce.input_identity(_stamp(_config(root, project), invocation=None))["config"] is None
    assert reproduce.input_identity({})["config"] is None


def test_input_identity_data_is_the_dataset_hashes_and_the_reads_digest() -> None:
    reads = {"rows_hashed": True, "sha256": "whole-provenance", "content_sha256": "reads-digest"}
    identity = reproduce.input_identity({"datasets": {"d.npz": "h1"}, "data_reads": reads})
    assert identity["data"] == {"datasets": {"d.npz": "h1"}, "data_reads_content_sha256": "reads-digest"}
    assert reproduce.input_identity({"datasets": {"d.npz": "h1"}})["data"] == {
        "datasets": {"d.npz": "h1"},
        "data_reads_content_sha256": None,
    }


def test_input_identity_data_ignores_read_statistics_outside_the_rows() -> None:
    first = {"rows_hashed": True, "sha256": "provenance-at-14:30", "content_sha256": "same-rows"}
    later = {"rows_hashed": True, "sha256": "provenance-after-the-night-session", "content_sha256": "same-rows"}
    one = reproduce.input_identity({"datasets": {}, "data_reads": first})
    two = reproduce.input_identity({"datasets": {}, "data_reads": later})
    assert one["data"] == two["data"]
    changed = reproduce.input_identity({"datasets": {}, "data_reads": {**later, "content_sha256": "other-rows"}})
    assert changed["data"] != one["data"]


def test_input_identity_data_from_database_reads_alone_needs_their_rows_hashed() -> None:
    reads = {"rows_hashed": True, "sha256": "p", "content_sha256": "d"}
    hashed = reproduce.input_identity({"datasets": {}, "data_reads": reads})
    assert hashed["data"] == {"datasets": {}, "data_reads_content_sha256": "d"}
    unhashed = reproduce.input_identity({"datasets": {}, "data_reads": {"rows_hashed": False, "sha256": "d"}})
    assert unhashed["data"] is None


def test_input_identity_data_is_unrecorded_with_no_datasets_and_no_reads() -> None:
    assert reproduce.input_identity({"datasets": {}, "data_reads": None})["data"] is None
    assert reproduce.input_identity({})["data"] is None


def test_input_identity_libraries_need_the_lock_digest() -> None:
    versions = {"python": "3.12.0"}
    recorded = reproduce.input_identity({"engine_versions": versions, "lock_sha256": "lock"})["libraries"]
    assert recorded == {"engine_versions": versions, "lock_sha256": "lock"}
    assert reproduce.input_identity({"engine_versions": versions, "lock_sha256": None})["libraries"] is None
    assert reproduce.input_identity({"engine_versions": versions})["libraries"] is None


def test_input_identity_rules_carry_the_profile_digest(root: Path, project: Path) -> None:
    config = _config(root, project, profile=_PROFILE)
    rules = reproduce.input_identity(_stamp(config))["rules"]
    assert rules == {
        "profile": "strict_profile",
        "profile_sha256": config_record(config)["profile"]["sha256"],
        "verdict_rules_version": "v1",
        "protocol_sha256": "p" * 64,
        "calibration": "cal-1",
    }


def test_input_identity_rules_are_unrecorded_without_the_profile_content(root: Path, project: Path) -> None:
    # The profile's name, the rules version and the protocol hash are all there; the floors are not.
    named_only = _stamp(_config(root, project))
    assert named_only["profile"] == "strict_profile"
    assert reproduce.input_identity(named_only)["rules"] is None
    assert reproduce.input_identity({})["rules"] is None


def test_compare_inputs_lists_rules_as_unrecorded_when_neither_run_hashed_its_profile(
    root: Path, project: Path
) -> None:
    identity = reproduce.input_identity(_stamp(_config(root, project)))
    assert reproduce.compare_inputs(identity, dict(identity)) == {"changed": [], "unrecorded": ["rules"]}


# --- compare_inputs --------------------------------------------------------------------------------------------


def test_compare_inputs_lists_the_groups_whose_values_differ() -> None:
    original = {"code": {"c": 1}, "config": {"h": 1}, "data": {"d": 1}}
    rerun = {"code": {"c": 1}, "config": {"h": 2}, "data": {"d": 3}}
    assert reproduce.compare_inputs(original, rerun) == {"changed": ["config", "data"], "unrecorded": []}


def test_compare_inputs_a_group_unrecorded_on_both_sides_is_unrecorded_not_changed() -> None:
    result = reproduce.compare_inputs({"data": None, "code": {"c": 1}}, {"data": None, "code": {"c": 1}})
    assert result == {"changed": [], "unrecorded": ["data"]}


def test_compare_inputs_a_group_recorded_on_one_side_only_is_both_changed_and_unrecorded() -> None:
    result = reproduce.compare_inputs({"code": None}, {"code": {"c": 1}})
    assert result == {"changed": ["code"], "unrecorded": ["code"]}


def test_compare_inputs_identical_recorded_groups_are_neither() -> None:
    same = {"code": {"c": 1}, "rules": {"r": 1}}
    assert reproduce.compare_inputs(same, dict(same)) == {"changed": [], "unrecorded": []}


# --- compare_results -------------------------------------------------------------------------------------------


def test_compare_results_identical_runs_have_no_differences_and_count_unmasked_leaves() -> None:
    report = {"a": 1, "b": {"c": 2, "d": [3, 4]}}
    scorecard = {"s": 5}
    result = reproduce.compare_results(
        _sealed(report=report, scorecard=scorecard, arrays={"signals.npy": "h"}),
        _sealed("r2", report=report, scorecard=scorecard, arrays={"signals.npy": "h"}),
    )
    # four report leaves (a, b.c, b.d[0], b.d[1]), one scorecard leaf, one array
    assert result == {"n_compared": 6, "differences": [], "masked_differences": []}


def test_compare_results_a_differing_leaf_is_reported_with_its_path_and_both_values() -> None:
    original = _sealed(report={"details": {"sharpe": 1.5, "trades": [1, 2]}})
    rerun = _sealed("r2", report={"details": {"sharpe": 1.25, "trades": [1, 7]}})
    result = reproduce.compare_results(original, rerun)
    assert result["differences"] == [
        {"path": "backtest_report.details.sharpe", "original": "1.5", "rerun": "1.25"},
        {"path": "backtest_report.details.trades[1]", "original": "2", "rerun": "7"},
    ]
    assert result["n_compared"] == 3


def test_compare_results_scorecard_paths_use_the_scorecard_root() -> None:
    result = reproduce.compare_results(_sealed(scorecard={"x": {"y": 1}}), _sealed("r2", scorecard={"x": {"y": 2}}))
    assert [d["path"] for d in result["differences"]] == ["scorecard.x.y"]


def test_compare_results_a_key_on_one_side_only_is_a_difference() -> None:
    original = _sealed(report={"a": 1, "only_original": 5})
    rerun = _sealed("r2", report={"a": 1, "only_rerun": 6})
    result = reproduce.compare_results(original, rerun)
    assert result["differences"] == [
        {"path": "backtest_report.only_original", "original": "5", "rerun": "<absent>"},
        {"path": "backtest_report.only_rerun", "original": "<absent>", "rerun": "6"},
    ]


def test_compare_results_a_list_index_on_one_side_only_is_a_difference() -> None:
    result = reproduce.compare_results(_sealed(report={"xs": [1, 2, 3]}), _sealed("r2", report={"xs": [1, 2]}))
    assert result["differences"] == [{"path": "backtest_report.xs[2]", "original": "3", "rerun": "<absent>"}]


def test_compare_results_a_container_against_a_scalar_is_a_difference() -> None:
    result = reproduce.compare_results(_sealed(report={"x": {"a": 1}}), _sealed("r2", report={"x": 1}))
    assert [d["path"] for d in result["differences"]] == ["backtest_report.x"]


def test_compare_results_empty_containers_have_no_leaves_and_equal_only_their_own_kind() -> None:
    same = reproduce.compare_results(_sealed(report={"a": {}, "b": []}), _sealed("r2", report={"a": {}, "b": []}))
    assert same["differences"] == []
    assert same["n_compared"] == 0
    other = reproduce.compare_results(_sealed(report={"a": {}}), _sealed("r2", report={"a": []}))
    assert [d["path"] for d in other["differences"]] == ["backtest_report.a"]


def test_compare_results_two_nans_are_equal_and_a_nan_differs_from_a_number() -> None:
    nan = float("nan")
    assert reproduce.compare_results(_sealed(report={"x": nan}), _sealed("r2", report={"x": nan}))["differences"] == []
    result = reproduce.compare_results(_sealed(report={"x": nan}), _sealed("r2", report={"x": 1.0}))
    assert [d["path"] for d in result["differences"]] == ["backtest_report.x"]


def test_compare_results_one_equals_one_point_zero_but_true_does_not_equal_one() -> None:
    assert reproduce.compare_results(_sealed(report={"x": 1}), _sealed("r2", report={"x": 1.0}))["differences"] == []
    result = reproduce.compare_results(_sealed(report={"x": True}), _sealed("r2", report={"x": 1}))
    assert result["differences"] == [{"path": "backtest_report.x", "original": "True", "rerun": "1"}]
    assert (
        reproduce.compare_results(_sealed(report={"x": True}), _sealed("r2", report={"x": True}))["differences"] == []
    )


def test_compare_results_none_is_not_the_same_as_a_missing_key() -> None:
    result = reproduce.compare_results(_sealed(report={"x": None}), _sealed("r2", report={}))
    assert result["differences"] == [{"path": "backtest_report.x", "original": "None", "rerun": "<absent>"}]


def test_compare_results_arrays_are_compared_by_hash_under_their_file_name() -> None:
    original = _sealed(arrays={"signals.npy": "h1", "equity.npy": "e1"})
    rerun = _sealed("r2", arrays={"signals.npy": "h2", "equity.npy": "e1"})
    result = reproduce.compare_results(original, rerun)
    assert result["differences"] == [{"path": "arrays.signals.npy", "original": "'h1'", "rerun": "'h2'"}]
    assert result["n_compared"] == 2


def test_compare_results_an_array_on_one_side_only_is_a_difference() -> None:
    result = reproduce.compare_results(_sealed(arrays={"signals.npy": "h1"}), _sealed("r2"))
    assert result["differences"] == [{"path": "arrays.signals.npy", "original": "'h1'", "rerun": "<absent>"}]


def test_compare_results_a_masked_path_that_differs_is_listed_but_is_not_a_difference() -> None:
    original = _sealed(report={"details": {"run_id": "r1", "sharpe": 1.5}}, scorecard={"correlation_pool_max": 0.1})
    rerun = _sealed("r2", report={"details": {"run_id": "r2", "sharpe": 1.5}}, scorecard={"correlation_pool_max": 0.4})
    result = reproduce.compare_results(original, rerun)
    assert result["differences"] == []
    assert result["masked_differences"] == ["backtest_report.details.run_id", "scorecard.correlation_pool_max"]
    assert result["n_compared"] == 1


def test_compare_results_a_masked_subtree_is_masked_at_every_level_below_it() -> None:
    original = _sealed(report={"details": {"holdout_access": {"prior_reads": 0, "keys": ["a"]}}})
    rerun = _sealed("r2", report={"details": {"holdout_access": {"prior_reads": 1, "keys": ["a", "b"]}}})
    result = reproduce.compare_results(original, rerun)
    assert result["differences"] == []
    assert result["masked_differences"] == [
        "backtest_report.details.holdout_access.keys[1]",
        "backtest_report.details.holdout_access.prior_reads",
    ]
    assert result["n_compared"] == 0


def test_compare_results_a_path_that_only_shares_a_prefix_string_with_a_mask_is_not_masked() -> None:
    original = _sealed(report={"details": {"run_id_extra": "a", "run_ids": "x"}})
    rerun = _sealed("r2", report={"details": {"run_id_extra": "b", "run_ids": "y"}})
    result = reproduce.compare_results(original, rerun)
    assert [d["path"] for d in result["differences"]] == [
        "backtest_report.details.run_id_extra",
        "backtest_report.details.run_ids",
    ]
    assert result["masked_differences"] == []


def test_is_masked_matches_the_pattern_itself_and_paths_below_it_by_key_or_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(reproduce.MASKED_PATHS, "scorecard.listing", "test")
    assert reproduce.is_masked("scorecard.listing")
    assert reproduce.is_masked("scorecard.listing.key")
    assert reproduce.is_masked("scorecard.listing[0]")
    assert not reproduce.is_masked("scorecard.listings")
    assert not reproduce.is_masked("scorecard")


def test_masked_paths_are_exactly_the_five_documented_fields_each_with_a_reason() -> None:
    assert set(reproduce.MASKED_PATHS) == {
        "backtest_report.details.run_id",
        "backtest_report.details.scorecard_path",
        "backtest_report.details.experiment_meta_path",
        "backtest_report.details.holdout_access",
        "scorecard.correlation_pool_max",
    }
    assert all(isinstance(reason, str) and reason for reason in reproduce.MASKED_PATHS.values())


def test_compare_results_long_values_are_cut_to_120_characters() -> None:
    result = reproduce.compare_results(_sealed(report={"x": "a" * 500}), _sealed("r2", report={"x": "b" * 500}))
    assert len(result["differences"][0]["original"]) == 120
    assert len(result["differences"][0]["rerun"]) == 120


# --- classify and the event ------------------------------------------------------------------------------------

_NO_INPUT_CHANGE = {"changed": [], "unrecorded": []}
_NO_DIFFERENCES = {"differences": []}
_A_DIFFERENCE = {"differences": [{"path": "p"}]}


def test_classify_same_inputs_and_results_is_reproduced() -> None:
    assert reproduce.classify(_NO_INPUT_CHANGE, _NO_DIFFERENCES) == "REPRODUCED"


def test_classify_same_inputs_and_a_differing_result_is_not_reproduced() -> None:
    assert reproduce.classify(_NO_INPUT_CHANGE, _A_DIFFERENCE) == "NOT_REPRODUCED"


def test_classify_a_changed_input_is_inputs_changed() -> None:
    assert reproduce.classify({"changed": ["data"], "unrecorded": []}, _NO_DIFFERENCES) == "INPUTS_CHANGED"


def test_classify_a_changed_input_wins_over_a_differing_result() -> None:
    assert reproduce.classify({"changed": ["code"], "unrecorded": []}, _A_DIFFERENCE) == "INPUTS_CHANGED"


def test_classify_an_unrecorded_input_alone_does_not_change_the_outcome() -> None:
    assert reproduce.classify({"changed": [], "unrecorded": ["data"]}, _NO_DIFFERENCES) == "REPRODUCED"


def test_reproduction_event_names_both_runs_and_carries_the_comparison(root: Path, project: Path) -> None:
    stamp = _stamp(_config(root, project, profile=_PROFILE))
    original = _sealed("orig", report={"x": 1}, stamp=stamp)
    rerun = _sealed("again", report={"x": 2}, stamp=dict(stamp, datasets={"d.npz": "other"}))
    event = reproduce.reproduction_event(original, rerun)
    assert event["alpha_id"] == "alpha_x"
    assert event["original_run_id"] == "orig"
    assert event["rerun_run_id"] == "again"
    assert event["outcome"] == "INPUTS_CHANGED"
    assert event["inputs_changed"] == ["data"]
    assert event["inputs_unrecorded"] == []
    assert event["n_compared"] == 1
    assert event["n_differences"] == 1
    assert event["differences"] == [{"path": "backtest_report.x", "original": "1", "rerun": "2"}]
    assert event["masked_differences"] == []
    assert event["masked_paths"] == sorted(reproduce.MASKED_PATHS)


def test_reproduction_event_keeps_only_the_first_fifty_differences_but_counts_them_all() -> None:
    original = _sealed(report={f"k{i:03d}": 0 for i in range(60)})
    rerun = _sealed("r2", report={f"k{i:03d}": 1 for i in range(60)})
    event = reproduce.reproduction_event(original, rerun)
    assert event["n_differences"] == 60
    assert len(event["differences"]) == 50
    assert event["differences"][0]["path"] == "backtest_report.k000"


# --- rebuild_config --------------------------------------------------------------------------------------------


def test_rebuild_config_restores_the_recorded_config_with_the_rerun_overrides(root: Path, project: Path) -> None:
    original = ValidationConfig(
        alpha_id="alpha_x",
        data_paths=["a.npz", "b.npz"],
        signal_threshold=0.45,
        skip_gate_b_tests=True,
        project_root=".",
        experiments_dir="somewhere",
        run_mode="exploratory",
    )
    stamp = {"invocation": invocation_record(original)}
    rebuilt = reproduce.rebuild_config(stamp, reproduces="orig", experiments_dir=str(root), project_root=str(project))
    assert rebuilt == dataclasses.replace(
        original,
        project_root=str(project),
        experiments_dir=str(root),
        reproduces="orig",
        run_mode="governed",
    )


def test_rebuild_config_turns_recorded_lists_back_into_the_tuples_the_config_declares(
    root: Path, project: Path
) -> None:
    original = ValidationConfig(
        alpha_id="alpha_x",
        data_paths=["a.npz"],
        allowed_data_roots=("r1", "r2"),
        required_data_provenance_fields=("f1",),
    )
    record = config_record(original)
    assert isinstance(record["allowed_data_roots"], list)
    rebuilt = reproduce.rebuild_config(
        {"invocation": {"config": record}}, reproduces="orig", experiments_dir=str(root), project_root=str(project)
    )
    assert rebuilt.allowed_data_roots == ("r1", "r2")
    assert rebuilt.required_data_provenance_fields == ("f1",)
    assert isinstance(rebuilt.data_paths, list)


def test_rebuild_config_restores_every_tuple_typed_field_including_an_optional_one(root: Path, project: Path) -> None:
    # Found from the annotation text, not with the code under test.
    tuple_fields = sorted(f.name for f in dataclasses.fields(ValidationConfig) if "tuple[" in str(f.type))
    assert "allowed_data_roots" in tuple_fields
    original = ValidationConfig(
        alpha_id="alpha_x", data_paths=["a.npz"], **{name: ("v1", "v2") for name in tuple_fields}
    )
    rebuilt = reproduce.rebuild_config(
        {"invocation": invocation_record(original)},
        reproduces="o",
        experiments_dir=str(root),
        project_root=str(project),
    )
    assert [getattr(rebuilt, name) for name in tuple_fields] == [("v1", "v2")] * len(tuple_fields)


def test_tuple_field_names_finds_a_tuple_by_default_value_or_by_annotation() -> None:
    @dataclasses.dataclass
    class Sample:
        by_default: tuple[str, ...] = ("a",)
        optional: tuple[str, ...] | None = None
        a_list: list[str] = dataclasses.field(default_factory=list)
        text: str | None = None

    assert reproduce._tuple_field_names(Sample) == {"by_default", "optional"}


def test_rebuild_config_refuses_a_record_with_a_field_this_version_does_not_have(root: Path, project: Path) -> None:
    record = config_record(ValidationConfig(alpha_id="alpha_x", data_paths=["a.npz"]))
    record["field_from_the_future"] = 1
    with pytest.raises(reproduce.ReproduceError, match="field_from_the_future"):
        reproduce.rebuild_config(
            {"invocation": {"config": record}}, reproduces="o", experiments_dir=str(root), project_root=str(project)
        )


def test_rebuild_config_refuses_a_stamp_without_a_config_record(root: Path, project: Path) -> None:
    for stamp in ({}, {"invocation": None}, {"invocation": {"config": None}}):
        with pytest.raises(reproduce.ReproduceError, match="no validation config"):
            reproduce.rebuild_config(stamp, reproduces="o", experiments_dir=str(root), project_root=str(project))


def test_rebuild_config_refuses_a_record_without_the_alpha(root: Path, project: Path) -> None:
    record = config_record(ValidationConfig(alpha_id="alpha_x", data_paths=["a.npz"]))
    del record["alpha_id"]
    with pytest.raises(reproduce.ReproduceError, match="alpha_id"):
        reproduce.rebuild_config(
            {"invocation": {"config": record}}, reproduces="o", experiments_dir=str(root), project_root=str(project)
        )


def test_rebuild_config_without_a_profile_never_loads_one(root: Path, project: Path) -> None:
    def explode(name: str) -> Any:
        raise AssertionError(f"loaded {name}")

    stamp = {"invocation": invocation_record(ValidationConfig(alpha_id="alpha_x", data_paths=["a.npz"]))}
    rebuilt = reproduce.rebuild_config(
        stamp, reproduces="o", experiments_dir=str(root), project_root=str(project), load_profile=explode
    )
    assert rebuilt.profile is None


def test_rebuild_config_loads_the_recorded_profile_by_name_and_checks_its_content(root: Path, project: Path) -> None:
    profile = ValidationProfile(name="strict_profile", is_strict=True, blocking_sub_gates=("g1",))
    stamp = {"invocation": invocation_record(_config(root, project, profile=profile))}
    asked: list[str] = []

    def load(name: str) -> ValidationProfile:
        asked.append(name)
        return profile

    rebuilt = reproduce.rebuild_config(
        stamp, reproduces="o", experiments_dir=str(root), project_root=str(project), load_profile=load
    )
    assert asked == ["strict_profile"]
    assert rebuilt.profile == profile


def test_rebuild_config_refuses_a_profile_whose_content_changed_since_the_run(root: Path, project: Path) -> None:
    recorded = ValidationProfile(name="strict_profile", is_strict=True, blocking_sub_gates=("g1",))
    edited = ValidationProfile(name="strict_profile", is_strict=True, blocking_sub_gates=("g1", "g2"))
    stamp = {"invocation": invocation_record(_config(root, project, profile=recorded))}
    with pytest.raises(reproduce.ReproduceError, match="sha256 differs"):
        reproduce.rebuild_config(
            stamp, reproduces="o", experiments_dir=str(root), project_root=str(project), load_profile=lambda _n: edited
        )


def test_rebuild_config_refuses_a_profile_that_cannot_be_loaded(root: Path, project: Path) -> None:
    profile = ValidationProfile(name="strict_profile", is_strict=True)
    stamp = {"invocation": invocation_record(_config(root, project, profile=profile))}

    def missing(name: str) -> Any:
        raise FileNotFoundError(f"no yaml for {name}")

    with pytest.raises(reproduce.ReproduceError, match="cannot be loaded"):
        reproduce.rebuild_config(
            stamp, reproduces="o", experiments_dir=str(root), project_root=str(project), load_profile=missing
        )


def test_rebuild_config_loads_a_repository_profile_by_default(root: Path, project: Path) -> None:
    from research.pipeline import _load_pipeline_profile

    profile = _load_pipeline_profile("vm_ul6_strict")
    stamp = {"invocation": invocation_record(_config(root, project, profile=profile))}
    rebuilt = reproduce.rebuild_config(stamp, reproduces="o", experiments_dir=str(root), project_root=str(project))
    assert rebuilt.profile == profile


# --- reproduce -------------------------------------------------------------------------------------------------


def test_reproduce_a_matching_rerun_appends_a_reproduced_event_and_returns_it(root: Path, project: Path) -> None:
    _original(root, project)
    rerun = _Rerun(root)
    record = reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    assert record["outcome"] == "REPRODUCED"
    assert record["original_run_id"] == "orig"
    assert record["rerun_run_id"] == "rerun1"
    assert record["inputs_changed"] == []
    assert record["n_differences"] == 0
    assert "backtest_report.details.run_id" in record["masked_differences"]
    assert _ledger(root) == [record]


def test_reproduce_hands_the_runner_a_governed_config_that_links_to_the_original(root: Path, project: Path) -> None:
    _original(root, project)
    rerun = _Rerun(root)
    reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    (config,) = rerun.configs
    assert config.reproduces == "orig"
    assert config.run_mode == "governed"
    assert config.experiments_dir == str(root)
    assert config.project_root == str(project)
    assert config.alpha_id == "alpha_x"


def test_reproduce_a_rerun_whose_result_differs_is_not_reproduced(root: Path, project: Path) -> None:
    _original(root, project)
    rerun = _Rerun(root, report=_report("rerun1", sharpe=0.25))
    record = reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    assert record["outcome"] == "NOT_REPRODUCED"
    assert [d["path"] for d in record["differences"]] == ["backtest_report.details.sharpe_oos"]
    assert _ledger(root) == [record]


def test_reproduce_a_rerun_on_a_different_dataset_is_inputs_changed_even_if_results_differ(
    root: Path, project: Path
) -> None:
    _original(root, project)
    rerun = _Rerun(root, report=_report("rerun1", sharpe=0.25), stamp_overrides={"datasets": {"d.npz": "x" * 64}})
    record = reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    assert record["outcome"] == "INPUTS_CHANGED"
    assert record["inputs_changed"] == ["data"]


def test_reproduce_asks_git_about_the_project_root(root: Path, project: Path) -> None:
    _original(root, project)
    asked: list[Path] = []

    def git(path: Path) -> tuple[str | None, bool | None]:
        asked.append(path)
        return COMMIT, False

    reproduce.reproduce("orig", root=root, project_root=project, runner=_Rerun(root), git=git)
    assert asked == [project]


def test_reproduce_refuses_a_dirty_tree_and_appends_nothing(root: Path, project: Path) -> None:
    _original(root, project)
    rerun = _Rerun(root)
    with pytest.raises(reproduce.ReproduceError, match="uncommitted"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, True))
    assert rerun.configs == []
    assert _ledger(root) == []


@pytest.mark.parametrize("state", [(None, None), (COMMIT, None), (None, False)])
def test_reproduce_refuses_a_tree_whose_state_git_cannot_say_and_appends_nothing(
    root: Path, project: Path, state: tuple[str | None, bool | None]
) -> None:
    _original(root, project)
    rerun = _Rerun(root)
    with pytest.raises(reproduce.ReproduceError, match="unknown"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(*state))
    assert rerun.configs == []
    assert _ledger(root) == []


def test_reproduce_refuses_a_different_commit_and_appends_nothing(root: Path, project: Path) -> None:
    _original(root, project)
    rerun = _Rerun(root)
    with pytest.raises(reproduce.ReproduceError, match="new evaluation"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(OTHER_COMMIT, False))
    assert rerun.configs == []
    assert _ledger(root) == []


def test_reproduce_has_no_way_to_rerun_on_other_code() -> None:
    import inspect

    assert "allow_different_code" not in inspect.signature(reproduce.reproduce).parameters
    with pytest.raises(SystemExit) as excinfo:
        status_cli.main(["evidence", "reproduce", "orig", "--allow-different-code"])
    assert excinfo.value.code == 2


def test_reproduce_refuses_a_run_that_recorded_no_invocation_and_appends_nothing(root: Path, project: Path) -> None:
    _original(root, project, invocation=None)
    rerun = _Rerun(root)
    with pytest.raises(reproduce.ReproduceError, match="did not record its invocation"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    assert rerun.configs == []
    assert _ledger(root) == []


def test_reproduce_refuses_a_run_that_is_not_sealed_and_appends_nothing(root: Path, project: Path) -> None:
    _write_run(root, "orig", stamp=_stamp(_config(root, project)), seal=False)
    with pytest.raises(reproduce.ReproduceError, match="not sealed"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=_Rerun(root), git=_git(COMMIT, False))
    assert _ledger(root) == []


def test_reproduce_refuses_a_rerun_that_left_no_sealed_run_and_appends_nothing(root: Path, project: Path) -> None:
    _original(root, project)
    for rerun in (_Rerun(root, seal=False), _Rerun(root, run_id=None)):
        with pytest.raises(reproduce.ReproduceError, match="no sealed Gate C run"):
            reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
        assert _ledger(root) == []


def test_reproduce_refuses_a_rerun_that_reused_the_original_run_id(root: Path, project: Path) -> None:
    _original(root, project)

    def rerun(_config: ValidationConfig) -> SimpleNamespace:
        return SimpleNamespace(run_id="orig")

    with pytest.raises(reproduce.ReproduceError, match="cannot reproduce itself"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=rerun, git=_git(COMMIT, False))
    assert _ledger(root) == []


def test_reproduce_turns_a_refused_governed_rerun_into_a_reproduce_error(root: Path, project: Path) -> None:
    _original(root, project)

    def refuse(_config: ValidationConfig) -> Any:
        raise GovernedRunRefused(["dirty_tree"])

    with pytest.raises(reproduce.ReproduceError, match="dirty_tree"):
        reproduce.reproduce("orig", root=root, project_root=project, runner=refuse, git=_git(COMMIT, False))
    assert _ledger(root) == []


# --- verify_all ------------------------------------------------------------------------------------------------


def _seal_validation(root: Path, alpha: str = "alpha_x", stamp: str = "20260101T000000Z_ab12cd34") -> Path:
    directory = root / "validations" / alpha / stamp
    directory.mkdir(parents=True)
    (directory / "feasibility_report.json").write_text("{}", encoding="utf-8")
    EvidenceWriter(root).seal(directory, alpha_id=alpha, mode=RunMode.GOVERNED)
    return directory


def test_verify_all_lists_every_sealed_directory_under_runs_and_validations(root: Path, project: Path) -> None:
    _original(root, project)
    _write_run(root, "unsealed", stamp=_stamp(_config(root, project)), seal=False)
    _seal_validation(root)
    assert reproduce.verify_all(root) == {
        "runs/orig": [],
        "validations/alpha_x/20260101T000000Z_ab12cd34": [],
    }


def test_verify_all_names_the_changed_files_of_a_tampered_directory(root: Path, project: Path) -> None:
    _original(root, project)
    directory = root / "runs" / "orig"
    (directory / "scorecard.json").write_text("{}", encoding="utf-8")
    (directory / "stray.txt").write_text("x", encoding="utf-8")
    assert reproduce.verify_all(root) == {"runs/orig": ["scorecard.json", "stray.txt"]}


def test_verify_all_with_run_ids_checks_only_those_runs(root: Path, project: Path) -> None:
    _original(root, project)
    _seal_validation(root)
    assert reproduce.verify_all(root, ["orig"]) == {"runs/orig": []}


def test_verify_all_refuses_a_named_run_that_is_missing_or_unsealed(root: Path, project: Path) -> None:
    _write_run(root, "unsealed", stamp=_stamp(_config(root, project)), seal=False)
    with pytest.raises(reproduce.ReproduceError, match="not found"):
        reproduce.verify_all(root, ["nope"])
    with pytest.raises(reproduce.ReproduceError, match="not sealed"):
        reproduce.verify_all(root, ["unsealed"])


def test_verify_all_reports_an_unreadable_manifest_as_a_changed_manifest(root: Path, project: Path) -> None:
    directory = _write_run(root, "r1", stamp=_stamp(_config(root, project)), seal=False)
    (directory / "manifest.json").write_text("[", encoding="utf-8")
    assert reproduce.verify_all(root) == {"runs/r1": ["manifest.json"]}


def test_verify_all_refuses_an_evidence_root_that_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(reproduce.ReproduceError, match="no evidence root"):
        reproduce.verify_all(tmp_path / "missing")


# --- evidence verify (CLI) -------------------------------------------------------------------------------------


def test_cli_verify_intact_evidence_exits_zero_and_counts_the_directories(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _original(root, project)
    _seal_validation(root)
    assert status_cli.main(["evidence", "verify"]) == 0
    out = capsys.readouterr().out
    assert "OK runs/orig" in out
    assert "OK validations/alpha_x/20260101T000000Z_ab12cd34" in out
    assert "checked 2 sealed directories, 0 changed" in out


def test_cli_verify_a_changed_file_exits_one_and_names_it(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _original(root, project)
    (root / "runs" / "orig" / "scorecard.json").write_text("{}", encoding="utf-8")
    assert status_cli.main(["evidence", "verify"]) == 1
    out = capsys.readouterr().out
    assert "CHANGED runs/orig: scorecard.json" in out
    assert "checked 1 sealed directories, 1 changed" in out


def test_cli_verify_named_runs_checks_only_those(root: Path, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _original(root, project)
    _write_run(root, "other", stamp=_stamp(_config(root, project)))
    (root / "runs" / "other" / "scorecard.json").write_text("{}", encoding="utf-8")
    assert status_cli.main(["evidence", "verify", "orig"]) == 0
    assert "checked 1 sealed directories, 0 changed" in capsys.readouterr().out


def test_cli_verify_an_unknown_run_exits_two(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert status_cli.main(["evidence", "verify", "nope"]) == 2
    assert "not found" in capsys.readouterr().err


def test_cli_verify_a_missing_evidence_root_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(tmp_path / "missing"))
    assert status_cli.main(["evidence", "verify"]) == 2
    assert "no evidence root" in capsys.readouterr().err


def test_cli_verify_json_carries_the_result_per_directory(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _original(root, project)
    (root / "runs" / "orig" / "scorecard.json").write_text("{}", encoding="utf-8")
    assert status_cli.main(["evidence", "verify", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["directories"] == {"runs/orig": ["scorecard.json"]}
    assert (payload["checked"], payload["changed"]) == (1, 1)


# --- evidence compare (CLI) ------------------------------------------------------------------------------------


def _pair(root: Path, project: Path, **second: Any) -> None:
    """Runs ``a`` and ``b`` that match, except as ``second`` says (``stamp`` overrides, ``scorecard``)."""
    config = _config(root, project, profile=_PROFILE)
    scorecard = {**_scorecard(), "sharpe_is": float("nan")}
    _write_run(root, "a", stamp=_stamp(config), scorecard=scorecard)
    _write_run(
        root,
        "b",
        stamp=_stamp(config, **second.get("stamp", {})),
        report=_report("b"),
        scorecard=second.get("scorecard", scorecard),
    )


def test_cli_compare_a_matching_pair_exits_zero_and_writes_nothing(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _pair(root, project)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert status_cli.main(["evidence", "compare", "a", "b"]) == 0
    out = capsys.readouterr().out
    assert "outcome: REPRODUCED" in out
    assert "inputs changed: none" in out
    assert "inputs unrecorded: none" in out
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before


def test_cli_compare_a_differing_result_exits_one_and_lists_the_path(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _pair(root, project, scorecard={**_scorecard(sharpe=0.5), "sharpe_is": float("nan")})
    assert status_cli.main(["evidence", "compare", "a", "b"]) == 1
    out = capsys.readouterr().out
    assert "outcome: NOT_REPRODUCED" in out
    assert "scorecard.sharpe_oos: 1.5 -> 0.5" in out


def test_cli_compare_a_changed_input_exits_three_and_names_the_group(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _pair(root, project, stamp={"git_commit": OTHER_COMMIT})
    assert status_cli.main(["evidence", "compare", "a", "b"]) == 3
    out = capsys.readouterr().out
    assert "outcome: INPUTS_CHANGED" in out
    assert "inputs changed: code" in out


def test_cli_compare_lists_a_group_neither_run_recorded(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _pair(root, project)
    for run_id in ("a", "b"):
        meta_path = root / "runs" / run_id / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["run_stamp"]["lock_sha256"] = None
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        (root / "runs" / run_id / "manifest.json").unlink()
        EvidenceWriter(root).seal(root / "runs" / run_id, alpha_id="alpha_x", mode=RunMode.GOVERNED)
    assert status_cli.main(["evidence", "compare", "a", "b"]) == 0
    assert "inputs unrecorded: libraries" in capsys.readouterr().out


def test_cli_compare_a_missing_run_exits_two(root: Path, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _pair(root, project)
    assert status_cli.main(["evidence", "compare", "a", "nope"]) == 2
    assert "not found" in capsys.readouterr().err


def test_cli_compare_a_tampered_run_exits_two(root: Path, project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _pair(root, project)
    (root / "runs" / "b" / "scorecard.json").write_text("{}", encoding="utf-8")
    assert status_cli.main(["evidence", "compare", "a", "b"]) == 2
    assert "scorecard.json" in capsys.readouterr().err


def test_cli_compare_json_carries_the_event_fields(
    root: Path, project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _pair(root, project)
    assert status_cli.main(["evidence", "compare", "a", "b", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "REPRODUCED"
    assert (payload["original_run_id"], payload["rerun_run_id"]) == ("a", "b")
    assert payload["masked_paths"] == sorted(reproduce.MASKED_PATHS)


# --- evidence reproduce (CLI) ----------------------------------------------------------------------------------


def _fake_reproduce(monkeypatch: pytest.MonkeyPatch, outcome: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(run_id: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"run_id": run_id, **kwargs})
        return {
            "event_id": "ev1",
            "alpha_id": "alpha_x",
            "original_run_id": run_id,
            "rerun_run_id": "again",
            "outcome": outcome,
            "inputs_changed": [],
            "inputs_unrecorded": [],
            "n_compared": 3,
            "n_differences": 0,
            "differences": [],
            "masked_differences": [],
            "masked_paths": [],
        }

    monkeypatch.setattr(reproduce, "reproduce", fake)
    return calls


@pytest.mark.parametrize(("outcome", "rc"), [("REPRODUCED", 0), ("NOT_REPRODUCED", 1), ("INPUTS_CHANGED", 3)])
def test_cli_reproduce_exits_by_outcome(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], outcome: str, rc: int
) -> None:
    calls = _fake_reproduce(monkeypatch, outcome)
    assert status_cli.main(["evidence", "reproduce", "orig"]) == rc
    out = capsys.readouterr().out
    assert f"outcome: {outcome}" in out
    assert "recorded: ev1" in out
    expected = {"run_id": "orig", "root": root.resolve(), "project_root": repo_root()}
    assert calls == [expected]


def test_cli_reproduce_a_refusal_exits_two(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(run_id: str, **_kwargs: Any) -> dict[str, Any]:
        raise reproduce.ReproduceError(f"{run_id} has uncommitted changes")

    monkeypatch.setattr(reproduce, "reproduce", refuse)
    assert status_cli.main(["evidence", "reproduce", "orig"]) == 2
    assert "uncommitted changes" in capsys.readouterr().err


def test_cli_reproduce_json_stdout_holds_only_the_record_even_if_the_rerun_prints(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    inner = _fake_reproduce(monkeypatch, "REPRODUCED")
    quiet = reproduce.reproduce

    def noisy(run_id: str, **kwargs: Any) -> dict[str, Any]:
        print("rerun progress")
        return quiet(run_id, **kwargs)

    monkeypatch.setattr(reproduce, "reproduce", noisy)
    assert status_cli.main(["evidence", "reproduce", "orig", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["outcome"] == "REPRODUCED"
    assert "rerun progress" in captured.err
    assert len(inner) == 1


def test_cli_dispatches_each_evidence_command_to_its_own_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    for name in ("cmd_evidence_init", "cmd_import_kills", "cmd_audit_stale"):
        monkeypatch.setattr(status_cli, name, lambda _args, name=name: seen.append(name) or 0)
    assert status_cli.main(["evidence", "init"]) == 0
    assert status_cli.main(["evidence", "import-kills", "--dry-run"]) == 0
    assert status_cli.main(["evidence", "audit-stale", "--dry-run"]) == 0
    assert seen == ["cmd_evidence_init", "cmd_import_kills", "cmd_audit_stale"]


# --- after the review of 260fee032: what a rerun may differ in, and what it must pin --------------------------------


def test_input_identity_config_ignores_how_the_checkout_and_the_evidence_root_are_spelled(tmp_path: Path) -> None:
    relative = ValidationConfig(alpha_id="alpha_x", data_paths=["d.npz"], project_root=".", run_mode="governed")
    absolute = ValidationConfig(
        alpha_id="alpha_x",
        data_paths=["d.npz"],
        project_root=str(tmp_path / "checkout"),
        experiments_dir=str(tmp_path / "evidence"),
        run_mode="governed",
        reproduces="orig",
        maker_days=("2026-10-01",),
    )
    assert reproduce.input_identity(_stamp(relative))["config"] == reproduce.input_identity(_stamp(absolute))["config"]


def test_input_identity_config_differs_when_the_engine_ran_other_days(root: Path, project: Path) -> None:
    config = _config(root, project)

    def identity(days: list[str]) -> Any:
        invocation = {"argv": [], "config": config_record(config), "engine": {"days": days}}
        return reproduce.input_identity(_stamp(config, invocation=invocation))["config"]

    assert identity(["2026-10-01", "2026-10-02"]) == identity(["2026-10-01", "2026-10-02"])
    assert identity(["2026-10-01", "2026-10-02"]) != identity(["2026-10-01", "2026-10-02", "2026-10-03"])


def test_rebuild_config_pins_the_days_the_original_engine_ran(root: Path, project: Path) -> None:
    config = _config(root, project)
    invocation = {
        "argv": [],
        "config": config_record(config),
        "engine": {"engine": "maker_engine", "days": ["2026-10-01", "2026-10-02"]},
    }
    rebuilt = reproduce.rebuild_config(
        _stamp(config, invocation=invocation), reproduces="orig", experiments_dir=str(root), project_root=str(project)
    )
    assert rebuilt.maker_days == ("2026-10-01", "2026-10-02")


def test_rebuild_config_leaves_the_days_open_for_a_run_without_engine_settings(root: Path, project: Path) -> None:
    config = _config(root, project)
    stamp = _stamp(config, invocation=invocation_record(config))
    assert stamp["invocation"]["engine"] is None
    rebuilt = reproduce.rebuild_config(stamp, reproduces="orig", experiments_dir=str(root), project_root=str(project))
    assert rebuilt.maker_days is None


@pytest.mark.parametrize("engine", [{"engine": "maker_engine"}, {"engine": "maker_engine", "days": None}, {}])
def test_rebuild_config_refuses_engine_settings_that_do_not_say_which_days_ran(
    root: Path, project: Path, engine: dict[str, Any]
) -> None:
    config = _config(root, project)
    stamp = _stamp(config, invocation={"argv": [], "config": config_record(config), "engine": engine})
    with pytest.raises(reproduce.ReproduceError, match="without the trading days"):
        reproduce.rebuild_config(stamp, reproduces="orig", experiments_dir=str(root), project_root=str(project))


def test_rebuild_config_pins_an_empty_list_of_days_as_recorded(root: Path, project: Path) -> None:
    config = _config(root, project)
    stamp = _stamp(config, invocation={"argv": [], "config": config_record(config), "engine": {"days": []}})
    rebuilt = reproduce.rebuild_config(stamp, reproduces="orig", experiments_dir=str(root), project_root=str(project))
    assert rebuilt.maker_days == ()


def test_the_config_keys_left_out_of_the_identity_are_the_ones_a_rerun_may_differ_in() -> None:
    from hft_platform.alpha._validation_types import RERUN_FREE_CONFIG_KEYS

    assert reproduce.VOLATILE_CONFIG_KEYS is RERUN_FREE_CONFIG_KEYS
    assert set(RERUN_FREE_CONFIG_KEYS) == {"reproduces", "project_root", "experiments_dir", "maker_days"}


def test_reproduction_event_carries_both_stored_verdicts(root: Path, project: Path) -> None:
    config = _config(root, project)
    killed = _report("orig")
    killed["details"]["verdict"] = {"verdict": "KILL"}
    passed = _report("rerun1")
    passed["details"]["verdict"] = {"verdict": "PASS"}
    _write_run(root, "orig", stamp=_stamp(config), report=killed)
    _write_run(root, "rerun1", stamp=_stamp(config), report=passed)

    event = reproduce.reproduction_event(reproduce.load_run(root, "orig"), reproduce.load_run(root, "rerun1"))

    assert event["original_verdict"] == "KILL"
    assert event["rerun_verdict"] == "PASS"
    assert event["outcome"] == "NOT_REPRODUCED"
    assert "backtest_report.details.verdict.verdict" in [d["path"] for d in event["differences"]]


def test_reproduction_event_verdict_is_none_when_the_report_stored_none(root: Path, project: Path) -> None:
    config = _config(root, project)
    _write_run(root, "orig", stamp=_stamp(config))
    _write_run(root, "rerun1", stamp=_stamp(config), report=_report("rerun1"))

    event = reproduce.reproduction_event(reproduce.load_run(root, "orig"), reproduce.load_run(root, "rerun1"))

    assert event["original_verdict"] is None
    assert event["rerun_verdict"] is None
