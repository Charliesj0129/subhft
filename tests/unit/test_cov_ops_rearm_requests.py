"""Coverage tests for hft_platform.ops.rearm_requests.pending fail-closed paths."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hft_platform.ops import rearm_requests as rr


@pytest.fixture
def fake_logger(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(rr, "logger", logger)
    return logger


def _drop(base: Path, name: str, content: str) -> Path:
    directory = rr.request_dir(base)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}{rr.REQUEST_SUFFIX}"
    path.write_text(content, encoding="utf-8")
    return path


def test_pending_without_directory_is_empty(tmp_path: Path) -> None:
    assert rr.pending(tmp_path) == []


def test_pending_skips_unreadable_request_and_keeps_it_for_the_operator(tmp_path: Path, fake_logger: MagicMock) -> None:
    bad = _drop(tmp_path, "bad", "{broken")

    assert rr.pending(tmp_path) == []

    assert bad.exists()
    assert fake_logger.warning.call_args.args == ("rearm_request_unreadable",)


@pytest.mark.parametrize("content", ["[]", '"s"', "3", "null"])
def test_pending_skips_non_object_payload(tmp_path: Path, fake_logger: MagicMock, content: str) -> None:
    bad = _drop(tmp_path, "bad", content)

    assert rr.pending(tmp_path) == []

    assert bad.exists()
    fake_logger.warning.assert_called_once_with("rearm_request_malformed", path=str(bad))


@pytest.mark.parametrize(
    "payload",
    [
        {"strategy_id": "S", "quarantine_token": "t"},
        {"request_id": "", "strategy_id": "S", "quarantine_token": "t"},
        {"request_id": 1, "strategy_id": "S", "quarantine_token": "t"},
        {"request_id": "r", "quarantine_token": "t"},
        {"request_id": "r", "strategy_id": "", "quarantine_token": "t"},
        {"request_id": "r", "strategy_id": None, "quarantine_token": "t"},
    ],
)
def test_pending_skips_request_without_id_or_strategy(tmp_path: Path, payload: dict) -> None:
    _drop(tmp_path, "x", json.dumps(payload))

    assert rr.pending(tmp_path) == []


@pytest.mark.parametrize("token", [None, "", 9, ["t"]])
def test_pending_never_treats_a_tokenless_request_as_authorization(
    tmp_path: Path, fake_logger: MagicMock, token: object
) -> None:
    path = _drop(tmp_path, "x", json.dumps({"request_id": "r", "strategy_id": "S", "quarantine_token": token}))

    assert rr.pending(tmp_path) == []

    assert path.exists()
    fake_logger.warning.assert_called_once_with("rearm_request_without_token", path=str(path), strategy_id="S")


def test_pending_returns_well_formed_requests_in_filename_order(tmp_path: Path) -> None:
    _drop(tmp_path, "b", json.dumps({"request_id": "b", "strategy_id": "S2", "quarantine_token": "tb"}))
    _drop(tmp_path, "a", json.dumps({"request_id": "a", "strategy_id": "S1", "quarantine_token": "ta"}))
    _drop(tmp_path, "c", "garbage")

    found = rr.pending(tmp_path)

    assert [(r.request_id, r.strategy_id, r.quarantine_token) for r in found] == [("a", "S1", "ta"), ("b", "S2", "tb")]


def test_consume_is_idempotent(tmp_path: Path) -> None:
    path = _drop(tmp_path, "a", json.dumps({"request_id": "a", "strategy_id": "S", "quarantine_token": "t"}))
    [request] = rr.pending(tmp_path)

    rr.consume(request)
    rr.consume(request)

    assert not path.exists()
