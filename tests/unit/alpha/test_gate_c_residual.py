from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.alpha import _gate_c as gate_c
from hft_platform.alpha import sub_gate_audit
from hft_platform.alpha.outcomes import Verdict, VerdictResult

_PAYLOAD = {
    "run_id": "run-gc-1",
    "config_hash": "cfg",
    "instrument": "TMFD6",
    "strategy_name": "r47",
    "engine": "maker_engine",
    "queue_model": "QueueDepletionFill",
    "calibration_profile_id": "uncalibrated",
    "data_source": "ck",
    "latency_profile": "shioaji_measured_p95",
    "pnl_pts": 2253.0,
    "n_fills": 39,
    "n_trading_days": 31,
    "equity_curve": None,
    "pnl_per_fill": 61.5,
    "adverse_fill_pct": 0.30,
    "fill_rate_per_day": 1.26,
    "daily_pnl": [2325.0] + [-2.4] * 30,
}


@pytest.mark.parametrize(
    ("daily", "expected"),
    [
        (None, 0.0),
        ([], 0.0),
        ([1.0, 2.5, -0.5], 3.0),
        ([{"pnl_pts": 4.0}, {"pnl_pts": -1.5}, {"other": 9}], 2.5),
        ([{"pnl_pts": 1.0}, 2.0, "3"], 6.0),
    ],
)
def test_daily_pnl_points_sums_plain_numbers_and_mapping_entries(daily, expected):
    assert gate_c._daily_pnl_points(daily) == expected


def test_daily_pnl_sequence_copies_its_input_and_treats_none_as_empty():
    source = [1.0, 2.0]

    copied = gate_c._daily_pnl_sequence(source)

    assert copied == source and copied is not source
    assert gate_c._daily_pnl_sequence(None) == []


def _manifest(tmp_path, text, alpha_id="a1"):
    path = tmp_path / "research" / "alphas" / alpha_id / "manifest.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return tmp_path


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "experiment_metadata:\n  search_trials: 40\n  search_trials_effective: 12\n",
            {"search_trials": 40, "search_trials_effective": 12},
        ),
        ("experiment_metadata:\n  search_trials: 0\n  search_trials_effective: -3\n", {}),
        ("experiment_metadata:\n  search_trials: true\n  search_trials_effective: 2.5\n", {}),
        ("experiment_metadata:\n  search_trials: 7\n", {"search_trials": 7}),
        ("experiment_metadata: not-a-mapping\n", {}),
        ("- just\n- a list\n", {}),
        ("other: 1\n", {}),
        ("key: [unclosed\n", {}),
    ],
    ids=[
        "both",
        "non_positive",
        "bool_and_float",
        "one",
        "scalar_metadata",
        "list_manifest",
        "no_metadata",
        "bad_yaml",
    ],
)
def test_the_search_record_keeps_only_positive_integer_trial_counts(tmp_path, text, expected):
    assert gate_c._search_record(_manifest(tmp_path, text), "a1") == expected


def test_a_missing_manifest_is_no_search_record(tmp_path):
    assert gate_c._search_record(tmp_path, "ghost") == {}


def _profile(thresholds):
    return SimpleNamespace(thresholds_for=lambda *, strategy_type: dict(thresholds))


@pytest.mark.parametrize(
    ("base", "profile", "expected"),
    [
        ({"min_fills": 100}, {"min_fills": 300}, {"min_fills": 300}),
        ({"min_fills": 500}, {"min_fills": 300}, {"min_fills": 500}),
        ({"max_drawdown_pct": 30}, {"max_drawdown_pct": 20}, {"max_drawdown_pct": 20}),
        ({"max_drawdown_pct": 10}, {"max_drawdown_pct": 20}, {"max_drawdown_pct": 10}),
        ({"unlisted_key": 5}, {"unlisted_key": 1}, {"unlisted_key": 1}),
        ({"min_fills": 100}, {"min_fills": True}, {"min_fills": True}),
        ({"min_fills": True}, {"min_fills": 300}, {"min_fills": 300}),
        ({"min_fills": "100"}, {"min_fills": 300}, {"min_fills": 300}),
        ({}, {"min_fills": 300}, {"min_fills": 300}),
    ],
    ids=[
        "higher_profile",
        "higher_base",
        "lower_profile",
        "lower_base",
        "unlisted",
        "bool_profile",
        "bool_base",
        "text_base",
        "new_key",
    ],
)
def test_a_profile_can_only_tighten_a_threshold_whose_direction_is_known(base, profile, expected):
    assert gate_c._merge_profile_thresholds(base, _profile(profile), strategy_type="maker") == expected


def test_without_a_profile_the_run_thresholds_are_copied_unchanged():
    base = {"min_fills": 100}

    merged = gate_c._merge_profile_thresholds(base, None, strategy_type="maker")

    assert merged == base and merged is not base


def test_maker_thresholds_come_from_the_research_config_or_are_empty(tmp_path):
    assert gate_c._load_maker_thresholds(tmp_path) == {}

    path = tmp_path / "config" / "research" / "gate_thresholds.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("maker:\n  min_fills: 250\ntaker:\n  min_fills: 9\n")

    assert gate_c._load_maker_thresholds(tmp_path) == {"min_fills": 250}


@pytest.mark.parametrize(
    ("curve", "expected"),
    [
        (None, []),
        ([5.0], []),
        (5.0, []),
        ([1.0, 4.0, 2.0], [3.0, -2.0]),
        (np.array([10.0, 10.0, 12.5]), [0.0, 2.5]),
    ],
)
def test_the_equity_curve_becomes_per_step_pnl_only_when_it_has_two_points(curve, expected):
    assert gate_c._equity_to_daily_pnl(curve) == expected


@pytest.mark.parametrize(
    ("verdict", "label", "expected"),
    [
        (Verdict.PASS, None, ("passed", [])),
        (Verdict.KILL, None, ("killed", ["g1"])),
        (Verdict.INVALID, None, ("invalid", ["g1"])),
        (Verdict.NEEDS_MORE_DAYS, "promising", ("sample_promising", ["g1"])),
        (Verdict.NEEDS_MORE_DAYS, "needs_more_sample", ("sample_needs_more_sample", ["g1"])),
        (Verdict.NEEDS_MORE_DAYS, "adequate", ("sample_needs_more_sample", ["g1"])),
        (Verdict.NEEDS_MORE_DAYS, None, ("sample_needs_more_sample", ["g1"])),
        (Verdict.INCONCLUSIVE, "promising", ("sample_inconclusive", ["g1"])),
    ],
)
def test_the_triage_status_names_the_verdict_in_the_legacy_vocabulary(verdict, label, expected):
    advisory = [{"name": "other", "metrics": {"sample_adequacy_label": "promising"}}]
    if label is not None:
        advisory.append({"name": "min_sample_size", "metrics": {"sample_adequacy_label": label}})

    assert gate_c._derive_triage_status(VerdictResult(verdict=verdict, failing=("g1",)), advisory) == expected


@pytest.fixture
def audit_on(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_ENABLED", "1")
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_PATH", str(path))
    sub_gate_audit._reset_cache_for_tests()
    yield path
    sub_gate_audit._reset_cache_for_tests()


def _invoke(payload=None, **kwargs):
    return gate_c._invoke_sub_gates(
        strategy_type="maker",
        result_payload=payload if payload is not None else dict(_PAYLOAD),
        thresholds={"sharpe_is_min": 0.5, "winning_day_pct_min": 55},
        profile=kwargs.pop("profile", None),
    )


def test_an_audit_row_is_written_for_each_invocation_when_the_flag_is_on(audit_on):
    provenance = {"data_range": "2025-01..2025-12", "cost_model_id": "cm1", "required_gates": ["gate_c"]}

    _invoke({**_PAYLOAD, "spec_provenance": provenance})

    (row,) = sub_gate_audit.read_runs()
    assert (row["run_id"], row["strategy_type"], row["strategy_name"], row["instrument"]) == (
        "run-gc-1",
        "maker",
        "r47",
        "TMFD6",
    )
    assert row["spec_provenance"]["cost_model_id"] == "cm1"
    assert row["profile_name"] == ""


def test_a_provenance_that_is_not_a_mapping_is_not_recorded(audit_on):
    _invoke({**_PAYLOAD, "spec_provenance": "text"})

    (row,) = sub_gate_audit.read_runs()
    assert "spec_provenance" not in row


def test_a_run_without_an_id_is_not_audited(audit_on):
    _invoke({**_PAYLOAD, "run_id": ""})

    assert sub_gate_audit.read_runs() == []


def test_no_audit_row_is_written_when_the_flag_is_off(audit_on, monkeypatch):
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_ENABLED", "0")

    _invoke()

    assert sub_gate_audit.read_runs() == []


def test_a_failing_audit_writer_never_breaks_the_validation(audit_on, monkeypatch):
    def explode(**kwargs):
        raise RuntimeError("audit disk full")

    monkeypatch.setattr(sub_gate_audit, "record_sub_gate_run", explode)

    advisory, blocking = _invoke()

    assert len(advisory) > 0
    assert blocking is None


def test_a_trade_pnl_list_that_cannot_be_read_is_ignored_rather_than_fatal():
    advisory, blocking = _invoke({**_PAYLOAD, "trade_pnl": 5})

    assert len(advisory) > 0 and blocking is None


def test_a_precomputed_replay_parity_report_is_passed_through_to_the_gates():
    def parity(payload):
        advisory, _ = _invoke(payload)
        return next(entry for entry in advisory if entry["name"] == "replay_parity")

    without = parity(dict(_PAYLOAD))
    with_report = parity({**_PAYLOAD, "replay_parity_report": {"match_pct": 99.0}})

    assert without["outcome"] == "not_applicable"
    assert "replay_parity_report missing" in without["details"]
    assert with_report["outcome"] != "not_applicable"
    assert "replay_parity_report missing" not in with_report["details"]
