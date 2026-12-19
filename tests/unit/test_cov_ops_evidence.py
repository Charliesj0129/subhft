"""Coverage tests for hft_platform.ops.evidence: re-arm ack proof, corrupt audit files, shared writer."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from hft_platform.ops import evidence
from hft_platform.ops.evidence import AutonomyEvidenceWriter

TRADING_DATE = date(2026, 12, 17)


@pytest.fixture
def writer(tmp_path: Path) -> AutonomyEvidenceWriter:
    w = AutonomyEvidenceWriter(tmp_path)
    w.set_trading_date(TRADING_DATE)
    return w


@pytest.fixture(autouse=True)
def clean_shared_writer() -> Any:
    evidence.reset_shared_autonomy_evidence_writer()
    yield
    evidence.reset_shared_autonomy_evidence_writer()


def _runtime_state(writer: AutonomyEvidenceWriter) -> dict[str, Any]:
    return json.loads((writer.base_dir / "runtime_state.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "record",
    [
        {"scope": "platform", "reason": "manual_rearm", "metadata": {"request_id": "r", "strategy_id": "S"}},
        {"scope": "strategy", "reason": "strategy_exception", "metadata": {"request_id": "r", "strategy_id": "S"}},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": None},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": ["request_id"]},
        {"scope": "strategy", "reason": "manual_rearm"},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": {"strategy_id": "S"}},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": {"request_id": "r"}},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": {"request_id": "", "strategy_id": "S"}},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": {"request_id": "r", "strategy_id": ""}},
        {"scope": "strategy", "reason": "manual_rearm", "metadata": {"request_id": 7, "strategy_id": "S"}},
    ],
)
def test_only_a_correlated_strategy_rearm_counts_as_a_recovery_ack(record: dict[str, Any]) -> None:
    assert AutonomyEvidenceWriter._is_strategy_rearm_ack(record) is False


def test_a_named_strategy_rearm_counts_as_a_recovery_ack() -> None:
    record = {"scope": "strategy", "reason": "manual_rearm", "metadata": {"request_id": "r", "strategy_id": "S"}}

    assert AutonomyEvidenceWriter._is_strategy_rearm_ack(record) is True


def test_system_start_transition_does_not_clear_a_platform_latch(writer: AutonomyEvidenceWriter) -> None:
    writer.record_transition(scope="platform", mode="PLATFORM_REDUCE_ONLY", reason="pnl_soft_limit")
    latched = _runtime_state(writer)["platform"]

    writer.record_transition(scope="platform", mode="NORMAL", reason="system_start", manual_rearm_required=False)

    assert _runtime_state(writer)["platform"] == latched
    assert latched["manual_rearm_required"] is True


def test_corrupt_scope_summary_is_rebuilt_without_losing_the_latch(writer: AutonomyEvidenceWriter) -> None:
    writer.session_dir.mkdir(parents=True)
    (writer.session_dir / "platform_degrade.json").write_text("{garbage", encoding="utf-8")

    record = writer.record_transition(scope="platform", mode="PLATFORM_REDUCE_ONLY", reason="rss_unhealthy")

    summary = json.loads((writer.session_dir / "platform_degrade.json").read_text(encoding="utf-8"))
    assert summary["events"] == [record]
    assert summary["latest"] == record
    assert _runtime_state(writer)["platform"]["manual_rearm_required"] is True


def test_corrupt_summary_json_restarts_the_transition_count(writer: AutonomyEvidenceWriter) -> None:
    writer.session_dir.mkdir(parents=True)
    (writer.session_dir / "summary.json").write_text("not json at all", encoding="utf-8")

    record = writer.record_transition(scope="platform", mode="PLATFORM_REDUCE_ONLY", reason="rss_unhealthy")

    summary = json.loads((writer.session_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["transition_count"] == 1
    assert summary["last_transition"] == record


def test_summary_counts_transitions_across_calls(writer: AutonomyEvidenceWriter) -> None:
    for _ in range(3):
        writer.record_transition(scope="platform", mode="PLATFORM_REDUCE_ONLY", reason="rss_unhealthy")

    summary = json.loads((writer.session_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["transition_count"] == 3


@pytest.mark.parametrize("metadata", [None, {}, {"strategy_id": ""}, {"strategy_id": "   "}, {"strategy_id": None}])
def test_strategy_transition_without_a_strategy_id_latches_no_strategy(
    writer: AutonomyEvidenceWriter, metadata: dict[str, Any] | None
) -> None:
    writer.record_transition(
        scope="strategy", mode="STRATEGY_QUARANTINED", reason="strategy_exception", metadata=metadata
    )

    state = _runtime_state(writer)
    assert state["strategies"] == {}
    assert state["platform"]["manual_rearm_required"] is False
    timeline = (writer.session_dir / "state_timeline.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(timeline) == 1


def test_unknown_scope_writes_audit_trail_but_changes_neither_latch_section(writer: AutonomyEvidenceWriter) -> None:
    record = writer.record_transition(scope="other", mode="X", reason="why")

    state = _runtime_state(writer)
    assert state["strategies"] == {}
    assert state["platform"]["manual_rearm_required"] is False
    assert json.loads((writer.session_dir / "state_timeline.jsonl").read_text(encoding="utf-8")) == record


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("tok-1", {"manual_rearm_required": True, "reason": "strategy_exception", "quarantine_token": "tok-1"}),
        ("", {"manual_rearm_required": True, "reason": "strategy_exception"}),
        (None, {"manual_rearm_required": True, "reason": "strategy_exception"}),
        (12, {"manual_rearm_required": True, "reason": "strategy_exception"}),
    ],
)
def test_strategy_latch_records_only_a_usable_quarantine_token(
    writer: AutonomyEvidenceWriter, token: object, expected: dict[str, Any]
) -> None:
    writer.record_transition(
        scope="strategy",
        mode="STRATEGY_QUARANTINED",
        reason="strategy_exception",
        metadata={"strategy_id": "S1", "quarantine_token": token},
    )

    assert _runtime_state(writer)["strategies"]["S1"] == expected


def test_shared_writer_is_a_singleton_and_a_later_base_dir_repoints_it(tmp_path: Path) -> None:
    first = evidence.get_shared_autonomy_evidence_writer(base_dir=tmp_path / "a")
    same = evidence.get_shared_autonomy_evidence_writer()
    repointed = evidence.get_shared_autonomy_evidence_writer(base_dir=str(tmp_path / "b"))

    assert first is same is repointed
    assert repointed.base_dir == tmp_path / "b"
    assert evidence.get_shared_autonomy_evidence_writer().base_dir == tmp_path / "b"


def test_reset_discards_the_shared_writer(tmp_path: Path) -> None:
    first = evidence.get_shared_autonomy_evidence_writer(base_dir=tmp_path / "a")

    evidence.reset_shared_autonomy_evidence_writer()
    second = evidence.get_shared_autonomy_evidence_writer(base_dir=tmp_path / "c")

    assert second is not first
    assert second.base_dir == tmp_path / "c"
