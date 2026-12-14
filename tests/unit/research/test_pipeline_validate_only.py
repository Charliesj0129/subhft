"""``research pipeline run --validate-only``: a governed measurement that can never promote."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from research import pipeline


def _drive(
    monkeypatch, tmp_path: Path, *, extra: list[str], passed: bool, mode: str = "strict", index_rc: int = 0
) -> dict[str, Any]:
    """Run the pipeline with every stage faked; return what ran, the exit code and the final report."""
    calls: dict[str, Any] = {"promote": 0, "kill": 0}
    validation = types.SimpleNamespace(
        passed=passed, scorecard_path=str(tmp_path / "scorecard.json"), to_dict=lambda: {"passed": passed}
    )

    def _promote(*_args: Any, **_kwargs: Any) -> Any:
        calls["promote"] += 1
        return types.SimpleNamespace(approved=True, to_dict=lambda: {"approved": True})

    def _kill(**_kwargs: Any) -> bool:
        calls["kill"] += 1
        return True

    monkeypatch.setattr(pipeline, "_bind_governed_evidence_root", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_run_factory_audit", lambda *a, **k: 0)
    monkeypatch.setattr(pipeline, "_run_factory_index", lambda *a, **k: index_rc)
    monkeypatch.setattr(pipeline, "_validate", lambda *a, **k: validation)
    monkeypatch.setattr(pipeline, "_promote", _promote)
    monkeypatch.setattr(pipeline, "record_gate_c_kill", _kill)
    monkeypatch.setenv("HFT_RESEARCH_ALLOW_TRIAGE", "1")

    command = "run" if mode == "strict" else "triage"
    argv = [command, "--alpha-id", "demo", "--owner", "tester", "--data", "d.npy", "--out-dir", str(tmp_path), *extra]
    args = pipeline.build_parser().parse_args(argv)
    calls["rc"] = int(args.func(args))
    report = next(tmp_path.glob("demo_*_pipeline_report.json"))
    calls["report"] = json.loads(report.read_text())
    return calls


def test_validate_only_pass_never_reaches_promotion(monkeypatch, tmp_path: Path) -> None:
    out = _drive(monkeypatch, tmp_path, extra=["--validate-only"], passed=True)

    assert out["promote"] == 0
    assert out["rc"] == 0
    assert out["report"]["promotable"] is False
    assert out["report"]["passed"] is False
    assert out["report"]["promotion_report"] is None
    assert any("--validate-only" in note for note in out["report"]["notes"])
    assert not any("Promotion not approved" in note for note in out["report"]["notes"])


def test_validate_only_pass_says_the_sealed_result_can_still_be_promoted_later(monkeypatch, tmp_path: Path) -> None:
    out = _drive(monkeypatch, tmp_path, extra=["--validate-only"], passed=True)

    (note,) = [note for note in out["report"]["notes"] if "--validate-only" in note]
    assert "this run promotes nothing" in note
    assert "`hft alpha promote` can still act on it" in note
    assert "not promotable" not in note


def test_validate_only_pass_with_a_failed_index_step_is_not_a_success(monkeypatch, tmp_path: Path) -> None:
    out = _drive(monkeypatch, tmp_path, extra=["--validate-only"], passed=True, index_rc=1)

    assert out["rc"] == 2
    assert out["promote"] == 0
    assert out["report"]["passed"] is False
    assert any("Factory index failed" in note for note in out["report"]["notes"])


def test_strict_pass_without_the_flag_still_promotes(monkeypatch, tmp_path: Path) -> None:
    out = _drive(monkeypatch, tmp_path, extra=[], passed=True)

    assert out["promote"] == 1
    assert out["rc"] == 0
    assert out["report"]["promotable"] is True


def test_validate_only_kill_is_still_recorded(monkeypatch, tmp_path: Path) -> None:
    out = _drive(monkeypatch, tmp_path, extra=["--validate-only"], passed=False)

    assert out["promote"] == 0
    assert out["kill"] == 1
    assert out["rc"] == 2
    assert out["report"]["promotable"] is False
    assert any("recorded in the kill ledger" in note for note in out["report"]["notes"])


def test_validate_only_is_not_a_triage_flag(monkeypatch, tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _drive(monkeypatch, tmp_path, extra=["--validate-only"], passed=True, mode="triage")

    assert excinfo.value.code == 2
