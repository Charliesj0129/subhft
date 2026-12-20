from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from hft_platform.alpha import experiments as experiments_module
from hft_platform.alpha import promotion
from hft_platform.alpha.promotion import PromotionConfig


def _config(**overrides):
    return PromotionConfig(alpha_id="alpha_a", owner="o", **overrides)


@pytest.mark.parametrize(
    ("scorecard", "override", "expected"),
    [
        ({"sharpe_oos": 2.5}, None, 0.10),
        ({"sharpe_oos": 2.0}, None, 0.10),
        ({"sharpe_oos": 1.7}, None, 0.07),
        ({"sharpe_oos": "1.2"}, None, 0.05),
        ({"sharpe_oos": 0.4}, None, 0.02),
        ({"sharpe_oos": "n/a"}, None, 0.02),
        ({}, None, 0.02),
        ({"sharpe_oos": 5.0}, 0.03, 0.03),
        ({"sharpe_oos": 5.0}, -1.0, 0.0),
    ],
)
def test_the_suggested_canary_weight_steps_with_the_oos_sharpe_unless_overridden(scorecard, override, expected):
    assert promotion._suggest_canary_weight(scorecard, override) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"passed": True}, "pass"),
        ({"passed": False}, "fail"),
        ({"passed": True, "outcome": "pass"}, "pass"),
        ({"passed": False, "outcome": "fail"}, "fail"),
        ({"passed": True, "outcome": "fail"}, "error"),
        ({"passed": False, "outcome": "pass"}, "error"),
        ({"passed": True, "outcome": "not-an-outcome"}, "error"),
        ({}, "error"),
        ({"outcome": "insufficient_sample"}, "insufficient_sample"),
    ],
)
def test_a_stored_sub_gate_payload_whose_fields_contradict_each_other_is_an_error(payload, expected):
    assert promotion._payload_outcome(payload) == expected


def test_an_explicit_paper_trade_summary_is_read_relative_to_the_project_root(tmp_path):
    (tmp_path / "summary.json").write_text(json.dumps({"session_count": 3}))

    summary, source, error = promotion._resolve_paper_trade_summary(
        _config(paper_trade_summary_path="summary.json"), tmp_path
    )

    assert (summary, source, error) == ({"session_count": 3}, "explicit", None)


def test_an_absolute_paper_trade_summary_path_is_used_as_given(tmp_path):
    target = tmp_path / "elsewhere" / "s.json"
    target.parent.mkdir()
    target.write_text("{}")

    summary, source, error = promotion._resolve_paper_trade_summary(
        _config(paper_trade_summary_path=str(target)), tmp_path / "unrelated"
    )

    assert (summary, source, error) == ({}, "explicit", None)


@pytest.mark.parametrize(
    ("content", "error_prefix"),
    [
        (None, "paper_trade_summary_path_not_found:"),
        ("{not json", "paper_trade_summary_read_error:"),
        ("[1, 2]", "paper_trade_summary_invalid_format"),
    ],
)
def test_an_unusable_explicit_paper_trade_summary_is_reported_not_guessed(tmp_path, content, error_prefix):
    if content is not None:
        (tmp_path / "summary.json").write_text(content)

    summary, source, error = promotion._resolve_paper_trade_summary(
        _config(paper_trade_summary_path="summary.json"), tmp_path
    )

    assert summary is None
    assert source == "explicit"
    assert error.startswith(error_prefix)


def test_without_an_explicit_path_the_summary_comes_from_the_tracker_sessions(tmp_path):
    sessions = tmp_path / "research" / "experiments" / "paper_trade" / "alpha_a" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "2024-03-01_x.json").write_text(
        json.dumps({"trading_day": "2024-03-01", "duration_seconds": 3600, "fills": 4})
    )

    summary, source, error = promotion._resolve_paper_trade_summary(_config(), tmp_path)

    assert (source, error) == ("tracker", None)
    assert summary["session_count"] == 1 and summary["total_fills"] == 4


def test_a_tracker_with_no_sessions_reports_them_missing(tmp_path):
    assert promotion._resolve_paper_trade_summary(_config(), tmp_path) == (
        None,
        "tracker",
        "paper_trade_sessions_missing",
    )


def test_a_tracker_that_returns_a_non_mapping_summary_or_raises_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(experiments_module.ExperimentTracker, "summarize_paper_trade", lambda self, alpha_id: [1])
    assert promotion._resolve_paper_trade_summary(_config(), tmp_path) == (
        None,
        "tracker",
        "paper_trade_summary_invalid_format",
    )

    def explode(self, alpha_id):
        raise RuntimeError("tracker down")

    monkeypatch.setattr(experiments_module.ExperimentTracker, "summarize_paper_trade", explode)
    assert promotion._resolve_paper_trade_summary(_config(), tmp_path) == (
        None,
        "tracker",
        "paper_trade_summary_tracker_error:tracker down",
    )


def test_the_scorecard_path_prefers_an_explicit_setting_then_the_latest_run_then_the_legacy_file(tmp_path):
    alpha_dir = tmp_path / "research" / "alphas" / "alpha_a"

    assert promotion._resolve_scorecard_path(tmp_path, _config(scorecard_path="sc.json"), alpha_dir) == (
        tmp_path / "sc.json"
    )
    assert promotion._resolve_scorecard_path(
        tmp_path, _config(scorecard_path="/abs/sc.json"), alpha_dir
    ).as_posix() == ("/abs/sc.json")
    assert promotion._resolve_scorecard_path(tmp_path, _config(), alpha_dir) == alpha_dir / "scorecard.json"

    run_dir = tmp_path / "research" / "experiments" / "runs" / "run-1"
    run_dir.mkdir(parents=True)
    scorecard = run_dir / "scorecard.json"
    scorecard.write_text("{}")
    (run_dir / "meta.json").write_text(
        json.dumps(
            {"run_id": "run-1", "alpha_id": "alpha_a", "timestamp": "2024-01-01", "scorecard_path": str(scorecard)}
        )
    )

    assert promotion._resolve_scorecard_path(tmp_path, _config(), alpha_dir) == scorecard


def test_the_latest_scorecard_skips_runs_without_a_file_and_gives_up_on_a_broken_tracker(tmp_path, monkeypatch):
    runs = tmp_path / "research" / "experiments" / "runs"
    for name, stamp, path in [("new", "2024-02-01", ""), ("mid", "2024-01-15", str(tmp_path / "gone.json"))]:
        (runs / name).mkdir(parents=True)
        (runs / name / "meta.json").write_text(
            json.dumps({"run_id": name, "alpha_id": "alpha_a", "timestamp": stamp, "scorecard_path": path})
        )
    old = runs / "old"
    old.mkdir()
    kept = old / "scorecard.json"
    kept.write_text("{}")
    (old / "meta.json").write_text(
        json.dumps({"run_id": "old", "alpha_id": "alpha_a", "timestamp": "2024-01-01", "scorecard_path": str(kept)})
    )

    assert promotion._latest_scorecard_from_runs(tmp_path, "alpha_a") == kept

    def explode(self, *args, **kwargs):
        raise RuntimeError("corrupt store")

    monkeypatch.setattr(experiments_module.ExperimentTracker, "list_runs", explode)
    assert promotion._latest_scorecard_from_runs(tmp_path, "alpha_a") is None


def test_a_missing_or_unreadable_stored_verdict_is_none(tmp_path):
    assert promotion._stored_gate_c_verdict(tmp_path / "absent.json") is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not json")
    assert promotion._stored_gate_c_verdict(broken) is None

    no_verdict = tmp_path / "plain.json"
    no_verdict.write_text(json.dumps({"details": {"verdict": "text"}}))
    assert promotion._stored_gate_c_verdict(no_verdict) is None

    list_payload = tmp_path / "list.json"
    list_payload.write_text("[1]")
    assert promotion._stored_gate_c_verdict(list_payload) is None


def test_the_git_commit_is_unknown_when_git_fails_or_is_missing(tmp_path, monkeypatch):
    assert promotion._git_commit(tmp_path) == "unknown"

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", no_git)
    assert promotion._git_commit(tmp_path) == "unknown"


def test_the_manifest_hash_is_empty_for_a_missing_or_malformed_manifest(tmp_path):
    assert promotion._load_manifest_artifact_hash(tmp_path) == ""

    (tmp_path / "manifest.yaml").write_text("- not\n- a mapping\n")
    assert promotion._load_manifest_artifact_hash(tmp_path) == ""

    (tmp_path / "manifest.yaml").write_text(yaml.safe_dump({"unexpected": "shape"}))
    assert promotion._load_manifest_artifact_hash(tmp_path) == ""
