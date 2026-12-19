"""Coverage tests for hft_platform.ops.flatten_gate failure and mismatch paths."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hft_platform.ops.flatten_gate import FlattenGate, FlattenStatus


@pytest.fixture
def gate(tmp_path: Path) -> FlattenGate:
    return FlattenGate(path=tmp_path / "ipc" / "flatten_request.json")


@pytest.mark.parametrize("content", ["{not json", "", "[1, 2]", '"text"', "12", "null"])
def test_read_request_returns_none_for_unparseable_or_non_object_file(gate: FlattenGate, content: str) -> None:
    gate.path.parent.mkdir(parents=True)
    gate.path.write_text(content, encoding="utf-8")

    assert gate.read_request() is None


def test_read_request_returns_none_when_the_path_cannot_be_read(tmp_path: Path) -> None:
    unreadable = FlattenGate(path=tmp_path / "is_a_directory")
    unreadable.path.mkdir()

    assert unreadable.read_request() is None


def test_claim_on_corrupt_file_claims_nothing_and_leaves_it_alone(gate: FlattenGate) -> None:
    gate.path.parent.mkdir(parents=True)
    gate.path.write_text("{corrupt", encoding="utf-8")

    assert gate.claim() is None
    assert gate.path.read_text(encoding="utf-8") == "{corrupt"


def test_fail_without_a_request_returns_false_and_writes_nothing(gate: FlattenGate) -> None:
    assert gate.fail("boom") is False
    assert not gate.path.exists()


def test_fail_for_another_request_id_does_not_mark_the_current_request(gate: FlattenGate) -> None:
    req = gate.submit(scope="all")
    before = gate.path.read_text(encoding="utf-8")

    assert gate.fail("boom", request_id=req.initiated_ns + 1) is False

    assert gate.path.read_text(encoding="utf-8") == before
    assert gate.read_request().status is FlattenStatus.PENDING


def test_fail_records_error_status_and_failed_symbols(gate: FlattenGate) -> None:
    req = gate.submit(scope="track", scope_id="t1", deadline_s=30)
    gate.claim()

    assert gate.fail("broker down", ["TMFL6", "TXFL6"], request_id=req.initiated_ns) is True

    stored = gate.read_request()
    assert stored.status is FlattenStatus.FAILED
    assert stored.error == "broker down"
    assert stored.failed_symbols == ["TMFL6", "TXFL6"]
    assert stored.scope == "track"
    assert stored.scope_id == "t1"


def test_fail_without_symbols_keeps_the_symbols_already_recorded(gate: FlattenGate) -> None:
    gate.submit()
    raw = json.loads(gate.path.read_text(encoding="utf-8"))
    raw["failed_symbols"] = ["PRIOR"]
    gate.path.write_text(json.dumps(raw), encoding="utf-8")

    assert gate.fail("boom") is True

    stored = gate.read_request()
    assert stored.status is FlattenStatus.FAILED
    assert stored.failed_symbols == ["PRIOR"]


def test_clear_swallows_os_errors_and_leaves_the_path_alone(tmp_path: Path) -> None:
    blocked = FlattenGate(path=tmp_path / "request_dir")
    blocked.path.mkdir()

    assert blocked.clear() is None
    assert blocked.path.is_dir()


def test_clear_removes_the_request_file_and_is_idempotent(gate: FlattenGate) -> None:
    gate.submit()

    gate.clear()
    gate.clear()

    assert not gate.path.exists()
    assert gate.read_request() is None
