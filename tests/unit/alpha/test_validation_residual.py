"""Residual coverage for alpha.validation: the publish step's refusal and per-gate ledger events."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hft_platform.alpha import validation
from hft_platform.alpha._validation_types import GateReport, ValidationConfig
from hft_platform.alpha.evidence import EvidenceWriter, GovernedRunRefused
from hft_platform.alpha.validation import _publish_governed_run


def _config() -> ValidationConfig:
    return ValidationConfig(alpha_id="alpha_x", data_paths=["d.npy"], run_mode="governed")


def _validation_dir(root: Path) -> Path:
    directory = root / "validations" / "alpha_x" / "s1"
    directory.mkdir(parents=True)
    (directory / "backtest_report.json").write_text("{}", encoding="utf-8")
    return directory


def _publish(
    tmp_path: Path, reports: dict[str, GateReport], *, start_commit: str | None = "abc123"
) -> tuple[EvidenceWriter, list[dict]]:
    writer = EvidenceWriter(tmp_path / "evidence")
    directory = _validation_dir(tmp_path / "evidence")
    _publish_governed_run(
        writer,
        config=_config(),
        root=tmp_path,
        validation_dir=directory,
        reports=reports,
        run_id="r1",
        experiment_meta_path=None,
        start_commit=start_commit,
    )
    return writer, list(writer.read_verdicts())


@pytest.mark.parametrize(
    ("state", "start_commit"),
    [(("abc123", True), "abc123"), ((None, None), None), (("abc123", None), "abc123")],
)
def test_publish_refuses_a_tree_that_is_dirty_or_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: tuple[str | None, bool | None], start_commit: str | None
) -> None:
    monkeypatch.setattr(validation, "git_state", lambda _root: state)
    writer = EvidenceWriter(tmp_path / "evidence")
    directory = _validation_dir(tmp_path / "evidence")
    with pytest.raises(GovernedRunRefused) as raised:
        _publish_governed_run(
            writer,
            config=_config(),
            root=tmp_path,
            validation_dir=directory,
            reports={},
            run_id="r1",
            experiment_meta_path=None,
            start_commit=start_commit,
        )
    assert "tree dirty or unknown when publishing" in raised.value.reasons
    assert not writer.ledger_path.exists()
    assert not (directory / "manifest.json").exists()


def test_publish_refuses_when_head_moved_and_names_both_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(validation, "git_state", lambda _root: ("bbb", False))
    with pytest.raises(GovernedRunRefused) as raised:
        _publish(tmp_path, {}, start_commit="aaa")
    assert raised.value.reasons == ("HEAD moved during the run: started on aaa, publishing on bbb",)


def test_publish_appends_one_event_per_gate_that_ran_and_skips_skipped_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(validation, "git_state", lambda _root: ("abc123", False))
    reports = {
        "gate_a": GateReport(gate="Gate A", passed=True, details={}),
        "gate_b": GateReport(gate="Gate B", passed=True, details={"skipped": True}),
        "gate_c": GateReport(gate="Gate C", passed=False, details={"verdict": {"verdict": "KILL"}}),
    }
    writer, events = _publish(tmp_path, reports)
    assert [(e["stage"], e["passed"]) for e in events] == [("gate_a", True), ("gate_c", False)]
    gate_c = events[1]
    assert gate_c["verdict"] == "KILL"
    assert "verdict_reason" not in gate_c
    assert "verdict" not in events[0]
    assert all(e["git_commit"] == "abc123" and e["alpha_id"] == "alpha_x" and e["run_id"] == "r1" for e in events)
    manifest_rel = next(iter(events[0]["evidence"]))
    assert json.loads((writer.root / manifest_rel).read_text(encoding="utf-8"))["alpha_id"] == "alpha_x"


def test_publish_records_an_unreadable_gate_c_verdict_as_invalid_with_its_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(validation, "git_state", lambda _root: ("abc123", False))
    reports = {"gate_c": GateReport(gate="Gate C", passed=True, details={"verdict": {"verdict": "MAYBE"}})}
    _, (event,) = _publish(tmp_path, reports)
    assert event["verdict"] == "INVALID"
    assert event["verdict_reason"] == "stored verdict unreadable: 'MAYBE'"
