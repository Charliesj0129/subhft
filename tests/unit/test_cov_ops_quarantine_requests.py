"""Coverage tests for hft_platform.ops.quarantine_requests.pending / is_expired."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hft_platform.ops import quarantine_requests as qr


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(qr, "logger", logger)
    return logger


def _drop(base: Path, name: str, content: str) -> Path:
    directory = qr.request_dir(base)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}{qr.REQUEST_SUFFIX}"
    path.write_text(content, encoding="utf-8")
    return path


def test_pending_without_directory_is_empty(tmp_path: Path) -> None:
    assert qr.pending(tmp_path) == []


def test_pending_skips_unreadable_json_and_leaves_the_file_in_place(tmp_path: Path, fake_logger: MagicMock) -> None:
    bad = _drop(tmp_path, "bad", "{not json")

    assert qr.pending(tmp_path) == []

    assert bad.exists()
    assert fake_logger.warning.call_args.args == ("quarantine_request_unreadable",)
    assert fake_logger.warning.call_args.kwargs["path"] == str(bad)


@pytest.mark.parametrize("content", ["[1, 2]", '"text"', "7", "null"])
def test_pending_skips_non_object_payload_and_logs_malformed(
    tmp_path: Path, fake_logger: MagicMock, content: str
) -> None:
    bad = _drop(tmp_path, "bad", content)

    assert qr.pending(tmp_path) == []

    assert bad.exists()
    fake_logger.warning.assert_called_once_with("quarantine_request_malformed", path=str(bad))


@pytest.mark.parametrize(
    "payload",
    [
        {"strategy_id": "S"},
        {"request_id": "", "strategy_id": "S"},
        {"request_id": 5, "strategy_id": "S"},
        {"request_id": "r"},
        {"request_id": "r", "strategy_id": ""},
        {"request_id": "r", "strategy_id": ["S"]},
    ],
)
def test_pending_skips_requests_missing_an_id_or_a_strategy(tmp_path: Path, payload: dict) -> None:
    _drop(tmp_path, "x", json.dumps(payload))

    assert qr.pending(tmp_path) == []


@pytest.mark.parametrize("reason", [None, "", 12, ["x"]])
def test_pending_defaults_a_missing_or_invalid_reason(tmp_path: Path, reason: object) -> None:
    _drop(tmp_path, "r1", json.dumps({"request_id": "r1", "strategy_id": "S", "reason": reason}))

    [request] = qr.pending(tmp_path)

    assert request.reason == "operator_request"
    assert request.strategy_id == "S"
    assert request.request_id == "r1"


@pytest.mark.parametrize("stamp", ["abc", [1], {"a": 1}, None, 0, ""])
def test_pending_maps_unusable_timestamp_to_zero_and_such_request_is_expired(tmp_path: Path, stamp: object) -> None:
    _drop(tmp_path, "r1", json.dumps({"request_id": "r1", "strategy_id": "S", "requested_at_ns": stamp}))

    [request] = qr.pending(tmp_path)

    assert request.requested_at_ns == 0
    assert qr.is_expired(request) is True


def test_pending_orders_by_filename_and_keeps_valid_requests_past_a_bad_one(
    tmp_path: Path, fake_logger: MagicMock
) -> None:
    _drop(tmp_path, "b", json.dumps({"request_id": "b", "strategy_id": "S2", "reason": "why", "requested_at_ns": 5}))
    _drop(tmp_path, "a", json.dumps({"request_id": "a", "strategy_id": "S1", "requested_at_ns": "9"}))
    _drop(tmp_path, "0bad", "nope")

    found = qr.pending(tmp_path)

    assert [(r.request_id, r.strategy_id, r.reason, r.requested_at_ns) for r in found] == [
        ("a", "S1", "operator_request", 9),
        ("b", "S2", "why", 5),
    ]


def test_is_expired_respects_ttl_boundary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(qr.timebase, "now_ns", lambda: 10_000_000_000)
    old = qr.QuarantineRequest(tmp_path / "x.json", "x", "S", "r", 7_000_000_000)

    assert qr.is_expired(old, max_age_s=2.0) is True
    assert qr.is_expired(old, max_age_s=3.0) is False


def test_consume_removes_the_request_and_is_idempotent(tmp_path: Path) -> None:
    path = _drop(tmp_path, "r1", json.dumps({"request_id": "r1", "strategy_id": "S"}))
    [request] = qr.pending(tmp_path)

    qr.consume(request)
    qr.consume(request)

    assert not path.exists()
