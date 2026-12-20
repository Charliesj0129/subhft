from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from hft_platform.alpha import experiments as exp
from hft_platform.alpha.experiments import ExperimentTracker

EDGE = exp.EDGE_METRIC_NAME


def _edge_report(**extra):
    return {
        "details": {
            "sub_gates_blocking": {"passed": True},
            "edge": {"name": "edge_per_round_trip", "metrics": {EDGE: 1.5}},
        },
        **extra,
    }


def _semantics(validated, status=None):
    return {
        "schema": "edge_metric_semantics.v1",
        "metric": EDGE,
        "source_gate": "edge_per_round_trip",
        "validated": validated,
        "supporting_gates_status": status if status is not None else {},
    }


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_700_000_000.0}
    monkeypatch.setattr(exp.timebase, "now_s", lambda: state["now"])
    return state


def _log(tracker, run_id, alpha_id="alpha_a", *, signals=None, equity=None, report=None, decision=None):
    return tracker.log_run(
        run_id=run_id,
        alpha_id=alpha_id,
        config_hash="cfg",
        data_paths=["d.npz"],
        metrics={"sharpe": 1.0},
        gate_status={"gate_c": False},
        scorecard_payload={},
        backtest_report_payload=report if report is not None else {},
        research_decision=decision,
        signals=signals,
        equity=equity,
        run_stamp={},
    )


def test_the_latest_run_of_each_alpha_supplies_its_signals_and_equity(tmp_path, clock):
    tracker = ExperimentTracker(tmp_path)
    _log(tracker, "old", signals=np.array([1.0, 1.0]), equity=np.array([10.0, 11.0]))
    clock["now"] += 100
    _log(tracker, "new", signals=np.array([2.0, 2.0]), equity=np.array([20.0, 22.0]))
    clock["now"] += 100
    _log(tracker, "other", alpha_id="alpha_b", signals=np.array([3.0]), equity=None)

    signals = tracker.latest_signals_by_alpha()
    equity = tracker.latest_equity_by_alpha()

    assert {k: v.tolist() for k, v in signals.items()} == {"alpha_a": [2.0, 2.0], "alpha_b": [3.0]}
    assert {k: v.tolist() for k, v in equity.items()} == {"alpha_a": [20.0, 22.0]}


def test_the_proxy_return_series_needs_at_least_two_returns_from_every_curve(tmp_path, clock):
    tracker = ExperimentTracker(tmp_path)
    _log(tracker, "a", alpha_id="alpha_a", equity=np.array([10.0, 11.0]))
    _log(tracker, "b", alpha_id="alpha_b", equity=np.array([20.0, 22.0]))

    assert tracker.proxy_returns() is None


def test_the_proxy_return_is_the_median_of_the_per_alpha_returns_over_the_shortest_curve(tmp_path, clock):
    tracker = ExperimentTracker(tmp_path)
    _log(tracker, "a", alpha_id="alpha_a", equity=np.array([100.0, 110.0, 121.0, 133.1]))
    _log(tracker, "b", alpha_id="alpha_b", equity=np.array([100.0, 100.0, 120.0]))
    _log(tracker, "c", alpha_id="alpha_c", equity=np.array([50.0]))

    proxy = tracker.proxy_returns()

    assert proxy == pytest.approx([(0.1 + 0.0) / 2, (0.1 + 0.2) / 2])


def _session(tracker, alpha_id, name, payload):
    path = tracker.paper_trade_dir / alpha_id / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    (path / name).write_text(json.dumps(payload))


def test_a_zero_length_session_is_counted_as_invalid_and_an_unparseable_day_has_no_span(tmp_path):
    tracker = ExperimentTracker(tmp_path)
    _session(tracker, "alpha_a", "a.json", {"trading_day": "not-a-day", "duration_seconds": 0, "pnl_bps": 2.0})
    _session(tracker, "alpha_a", "b.json", {"trading_day": "2024-03-01", "duration_seconds": 600, "pnl_bps": -1.0})

    summary = tracker.summarize_paper_trade("alpha_a")

    assert summary["invalid_session_duration_count"] == 1
    assert summary["session_count"] == 2
    assert summary["calendar_span_days"] == 0
    assert summary["distinct_trading_days"] == 2


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("not a mapping", "must be a mapping"),
        ({"status": "winning", "reason": "r"}, "status must be one of"),
        ({"status": "keep", "reason": "   "}, "reason must be non-empty"),
        ({"status": "keep", "reason": "r", "evidence": 5}, "evidence must be a string or list"),
    ],
)
def test_a_malformed_research_decision_is_rejected(payload, message):
    with pytest.raises((TypeError, ValueError), match=message):
        exp._normalize_research_decision(payload)


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [(None, []), ("one", ["one"]), (["a", "", "b"], ["a", "b"]), (("x",), ["x"])],
)
def test_research_decision_evidence_is_normalised_to_a_list_of_non_empty_strings(evidence, expected):
    decision = exp._normalize_research_decision({"status": " keep ", "reason": " why ", "evidence": evidence})

    assert decision["evidence"] == expected
    assert (decision["status"], decision["reason"]) == ("keep", "why")


def test_the_decider_is_stored_as_text_and_an_empty_status_means_no_decision():
    assert exp._normalize_research_decision({"status": "keep", "reason": "r", "decided_by": 7})["decided_by"] == "7"
    assert exp._normalize_research_decision({"status": "", "reason": "r"}) == {}
    assert exp._normalize_research_decision(None) == {}


def test_the_keep_guard_only_acts_on_keep_decisions_that_rest_on_an_edge_metric():
    keep = {"status": "keep", "reason": "r", "evidence": []}

    assert exp._guard_keep_requires_validated_edge(None, _edge_report()) is None
    assert exp._guard_keep_requires_validated_edge("keep", _edge_report()) == "keep"
    assert exp._guard_keep_requires_validated_edge(keep, {"details": {}}) is keep
    failed = {"status": "failed", "reason": "r"}
    assert exp._guard_keep_requires_validated_edge(failed, _edge_report()) is failed


def test_an_unvalidated_edge_downgrades_a_keep_and_names_the_failing_gates():
    report = _edge_report()
    report["details"]["edge_metric_semantics"] = _semantics(False, {"inventory_mtm": "fail", "power": "pass"})
    keep = {"status": "keep", "reason": "r", "evidence": ["prior"]}

    guarded = exp._guard_keep_requires_validated_edge(keep, report)

    assert guarded == {
        "status": "blocked_by_audit",
        "reason": "edge_metric_unvalidated:inventory_mtm",
        "evidence": ["inventory_mtm", "prior"],
        "decided_by": "edge_validation_guard",
    }


def test_an_unstamped_edge_is_treated_as_unvalidated():
    guarded = exp._guard_keep_requires_validated_edge({"status": "keep", "reason": "r"}, _edge_report())

    assert guarded["reason"] == "edge_metric_unvalidated:unstamped"


def test_a_validated_edge_keeps_its_keep():
    report = _edge_report()
    report["details"]["edge_metric_semantics"] = _semantics(True, {"inventory_mtm": "pass"})
    keep = {"status": "keep", "reason": "r"}

    assert exp._guard_keep_requires_validated_edge(keep, report) is keep


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ("not a mapping", None),
        ({"sub_gates_blocking": {"passed": True}}, {"passed": True}),
        ({"details": {"sub_gates_blocking": {"passed": False}}}, {"passed": False}),
        ({"details": "text", "sub_gates_blocking": ["list"]}, None),
    ],
)
def test_the_gate_c_blocking_payload_is_found_in_either_location(report, expected):
    assert exp._gate_c_blocking_payload(report) == expected


@pytest.mark.parametrize(
    "blocking",
    [{}, {"triage_status": "pending"}, {"triage_status": "", "passed": None}],
)
def test_a_gate_c_payload_with_no_outcome_yields_no_decision(blocking):
    assert exp._derive_research_decision({"sub_gates_blocking": blocking}) == {}
    assert exp._derive_research_decision("garbage") == {}


@pytest.mark.parametrize(
    ("verdict", "triage", "status", "reason"),
    [
        ("PASS", "", "keep", "gate_c_verdict_pass"),
        ("INVALID", "", "invalid", "gate_c_verdict_invalid"),
        ("NEEDS-MORE-DAYS", "sample_promising", "promising", "gate_c_verdict_needs_more_days"),
        ("NEEDS-MORE-DAYS", "sample_needs_more_sample", "needs_more_sample", "gate_c_verdict_needs_more_days"),
        ("NEEDS-MORE-DAYS", "sample_inconclusive", "needs_more_sample", "gate_c_verdict_needs_more_days"),
        ("NEEDS-MORE-DAYS", "other", "needs_more_sample", "gate_c_verdict_needs_more_days"),
        ("INCONCLUSIVE", "sample_promising", "inconclusive", "gate_c_verdict_inconclusive"),
        ("INCONCLUSIVE", "", "inconclusive", "gate_c_verdict_inconclusive"),
    ],
)
def test_a_stored_gate_c_verdict_decides_without_being_re_derived(verdict, triage, status, reason):
    blocking = {"verdict": {"verdict": verdict}, "triage_status": triage, "passed": False}

    decision = exp._derive_research_decision({"sub_gates_blocking": blocking})

    assert decision == {"status": status, "reason": reason, "evidence": [], "decided_by": "gate_c"}


def test_a_stored_kill_verdict_maps_the_failing_gate_names_to_a_status():
    blocking = {"verdict": {"verdict": "KILL"}, "failing": ["gate_c.replay_parity", "cost_model:missing"]}

    decision = exp._derive_research_decision({"sub_gates_blocking": blocking})

    assert decision["status"] == "blocked_by_audit"
    assert decision["reason"] == "gate_c_audit_blocker:gate_c.replay_parity|cost_model:missing"
    assert decision["evidence"] == ["gate_c.replay_parity", "cost_model:missing"]


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        ([{"name": "a"}, {"name": "b"}, {"name": "a"}], ["a", "b"]),
        (["plain", {"name": ""}, 7], ["plain", "7"]),
        ("not a list", []),
    ],
)
def test_failing_gate_names_come_from_mappings_or_plain_entries(failing, expected):
    assert exp._gate_c_blocking_names({"failing": failing}) == expected


@pytest.mark.parametrize(
    ("names", "status"),
    [
        ([], "failed"),
        (["unknown_gate"], "failed"),
        (["max_drawdown", "replay_parity"], "blocked_by_parity"),
        (["max_drawdown"], "blocked_by_risk"),
        (["max_drawdown", "data_ul", "replay_parity"], "blocked_by_audit"),
        (["GATE_C.Cost_Model"], "blocked_by_audit"),
        (["anything:missing"], "blocked_by_audit"),
    ],
)
def test_the_most_severe_failure_class_wins(names, status):
    assert exp._gate_c_failure_status(names) == status


def test_a_failure_class_outside_the_precedence_list_fails_closed(monkeypatch):
    monkeypatch.setitem(exp.GATE_C_FAILURE_DECISION_BY_NAME, "novel_gate", "brand_new_status")

    assert exp._gate_c_failure_status(["novel_gate"]) == "failed"


def test_a_killed_gate_c_without_failing_entries_still_reports_a_failure():
    blocking = {"triage_status": "killed", "triage_reasons": ["why"]}

    decision = exp._derive_research_decision({"sub_gates_blocking": blocking})

    assert decision["status"] == "failed"
    assert decision["reason"] == "gate_c_blocking_failed:unknown"
    assert decision["evidence"] == ["why"]


def test_edge_semantics_are_stamped_at_the_top_level_when_the_report_has_no_details_mapping():
    report = {"gate": {"name": "edge_per_round_trip", "metrics": {EDGE: 2.0}, "passed": True}}

    scorecard, stamped = exp._stamp_edge_metric_semantics({"a": 1}, report)

    assert stamped["edge_metric_semantics"] == scorecard["edge_metric_semantics"]
    assert "details" not in stamped
    assert scorecard["edge_metric_semantics"]["validated"] is False
    assert set(scorecard["edge_metric_semantics"]["supporting_gates_status"].values()) == {"pass", "absent"}
    assert "edge_metric_semantics" not in report


def test_a_report_without_the_edge_metric_is_not_stamped():
    scorecard, stamped = exp._stamp_edge_metric_semantics({"a": 1}, {"details": {}})

    assert scorecard == {"a": 1}
    assert stamped == {"details": {}}


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "7"])
def test_a_json_object_loader_returns_none_for_anything_that_is_not_an_object(tmp_path, content):
    (tmp_path / "x.json").write_text(content)

    assert exp._load_json_object(str(tmp_path / "x.json")) is None


def test_a_json_object_loader_returns_none_for_an_empty_or_missing_path(tmp_path):
    assert exp._load_json_object("") is None
    assert exp._load_json_object(str(tmp_path / "missing.json")) is None


def test_a_json_object_loader_returns_the_parsed_object(tmp_path):
    (tmp_path / "x.json").write_text('{"a": 1}')

    assert exp._load_json_object(str(tmp_path / "x.json")) == {"a": 1}


def test_edge_semantics_are_found_inside_nested_lists_and_ignored_when_malformed():
    good = _semantics(True)
    bad = dict(good, metric="other")

    assert exp._find_edge_metric_semantics({"a": [{"x": 1}, {"edge_metric_semantics": good}]}) == good
    assert exp._find_edge_metric_semantics([[{"edge_metric_semantics": good}]]) == good
    assert exp._find_edge_metric_semantics({"edge_metric_semantics": bad}) is None
    assert exp._find_edge_metric_semantics("text") is None


def test_validation_requires_a_stamp_and_a_literal_true():
    assert exp._edge_metric_semantics_validation({}) == (False, [])
    no_map = {"edge_metric_semantics": dict(_semantics(True), supporting_gates_status="x")}
    assert exp._edge_metric_semantics_validation(no_map) == (True, [])
    truthy = {"edge_metric_semantics": _semantics("yes", {"b": "fail", "a": "absent", "c": "pass"})}
    assert exp._edge_metric_semantics_validation(truthy) == (False, ["a", "b"])


def test_a_legacy_session_that_ends_when_it_starts_gets_the_default_length():
    stamp = "2024-03-01T01:00:00+00:00"

    legacy = exp._paper_session_from_dict({"started_at": stamp, "ended_at": stamp}, alpha_id="x")
    unparseable = exp._paper_session_from_dict({"started_at": "bad", "ended_at": "bad"}, alpha_id="x")
    explicit_zero = exp._paper_session_from_dict(
        {"started_at": stamp, "ended_at": stamp, "duration_seconds": 0}, alpha_id="x"
    )
    bad_duration = exp._paper_session_from_dict(
        {"started_at": stamp, "ended_at": "2024-03-01T01:10:00+00:00", "duration_seconds": "n/a"}, alpha_id="x"
    )

    assert legacy.duration_seconds == exp.LEGACY_ZERO_DURATION_FALLBACK_SECONDS
    assert unparseable.duration_seconds == 0
    assert explicit_zero.duration_seconds == 0
    assert bad_duration.duration_seconds == 600
    assert bad_duration.session_duration_minutes == 10


@pytest.mark.parametrize(
    ("payload", "expected_minutes"),
    [({"duration_seconds": 300, "session_duration_minutes": "oops"}, 5), ({"duration_seconds": 300}, 5)],
)
def test_a_garbled_session_minutes_value_is_recomputed_from_the_duration(payload, expected_minutes):
    row = exp._paper_session_from_dict(payload, alpha_id="x")

    assert row.session_duration_minutes == expected_minutes


def test_a_session_with_only_a_start_runs_until_now_and_a_future_start_gets_the_default_length(clock):
    now = datetime.fromtimestamp(clock["now"], tz=UTC)

    past_start, past_end = exp._resolve_session_window(
        started_at=(now - timedelta(minutes=5)).isoformat(), ended_at=None, default_minutes=60
    )
    future_start, future_end = exp._resolve_session_window(
        started_at=(now + timedelta(minutes=5)).isoformat(), ended_at=None, default_minutes=60
    )

    assert past_end - past_start == timedelta(minutes=5)
    assert future_end - future_start == timedelta(minutes=60)


@pytest.mark.parametrize(
    ("started", "ended", "strict", "expected"),
    [
        ("bad", "2024-01-01T00:00:00", False, 0),
        ("2024-01-01T00:00:00", "bad", False, 0),
        ("2024-01-02T00:00:00", "2024-01-01T00:00:00", False, 0),
        ("2024-01-01T00:00:00", "2024-01-01T00:01:30", True, 90),
    ],
)
def test_a_lenient_duration_reads_bad_input_as_zero(started, ended, strict, expected):
    assert exp._session_duration_seconds(started, ended, strict=strict) == expected


@pytest.mark.parametrize(
    ("started", "ended", "message"),
    [
        ("bad", "2024-01-01T00:00:00", "invalid_started_at: bad"),
        ("2024-01-01T00:00:00", "bad", "invalid_ended_at: bad"),
        ("2024-01-02T00:00:00", "2024-01-01T00:00:00", "invalid_session_window"),
    ],
)
def test_a_strict_duration_rejects_bad_input(started, ended, message):
    with pytest.raises(ValueError, match=message):
        exp._session_duration_seconds(started, ended, strict=True)


def _logged_run(tmp_path, run_id, *, timestamp, gate_c=False, alpha_id="alpha_a", meta_run_id=None):
    run_dir = tmp_path / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "payload.bin").write_bytes(b"x" * 100)
    meta = {
        "run_id": meta_run_id or run_id,
        "alpha_id": alpha_id,
        "timestamp": timestamp,
        "gate_status": {"gate_c": gate_c},
    }
    (run_dir / "meta.json").write_text(json.dumps(meta))
    return run_dir


def _old(days=200):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def test_gc_keeps_promoted_and_gate_c_runs_and_ignores_unreadable_promotion_files(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(exp.timebase, "now_s", lambda: datetime.now(UTC).timestamp())
    base = tmp_path / "exp"
    base.mkdir()
    _logged_run(base, "promoted", timestamp=_old())
    _logged_run(base, "passed", timestamp=_old(), gate_c=True)
    _logged_run(base, "stale", timestamp=_old())
    _logged_run(base, "fresh", timestamp=_old(1))
    promos = tmp_path / "promos" / "nested"
    promos.mkdir(parents=True)
    (promos / "a.yaml").write_text("run_id: promoted\n")
    (promos / "b.yaml").write_text("- just\n- a list\n")
    (promos / "c.yaml").write_text("run_id: ''\n")
    (promos / "d.yaml").write_text("key: [unclosed\n")

    report = exp.gc_experiment_runs(base_dir=base, older_than_days=90, apply=False, promotions_dir=str(promos.parent))

    assert report["candidates"] == 1
    assert report["candidate_runs"][0]["run_id"] == "stale"
    assert report["candidate_runs"][0]["size_bytes"] > 100
    reasons = {row["run_id"]: row["reason"] for row in report["preserved_runs"]}
    assert reasons == {"promoted": "promoted", "passed": "gate_c_passed"}
    assert report["deleted"] == 0 and report["deleted_runs"] == []
    assert (base / "runs" / "stale").exists()


def test_gc_skips_runs_whose_directory_or_timestamp_cannot_be_resolved(tmp_path, monkeypatch):
    monkeypatch.setattr(exp.timebase, "now_s", lambda: datetime.now(UTC).timestamp())
    base = tmp_path / "exp"
    base.mkdir()
    _logged_run(base, "renamed", timestamp=_old(), meta_run_id="somewhere-else")
    _logged_run(base, "no_clock", timestamp="not-a-time")

    report = exp.gc_experiment_runs(base_dir=base, older_than_days=1, promotions_dir=str(tmp_path / "none"))

    assert (report["candidates"], report["preserved"]) == (0, 0)


def test_gc_deletes_stale_runs_only_when_applied_and_reports_what_a_failed_delete_left(tmp_path, monkeypatch):
    monkeypatch.setattr(exp.timebase, "now_s", lambda: datetime.now(UTC).timestamp())
    base = tmp_path / "exp"
    base.mkdir()
    _logged_run(base, "gone", timestamp=_old())
    _logged_run(base, "stuck", timestamp=_old())
    real_rmtree = shutil.rmtree

    def selective(path, *args, **kwargs):
        if path.name == "stuck":
            raise OSError("busy")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", selective)

    report = exp.gc_experiment_runs(
        base_dir=base, older_than_days=90, apply=True, promotions_dir=str(tmp_path / "none")
    )

    assert report["candidates"] == 2
    assert [row["run_id"] for row in report["deleted_runs"]] == ["gone"]
    assert report["freed_bytes"] > 100
    assert not (base / "runs" / "gone").exists()
    assert (base / "runs" / "stuck").exists()
