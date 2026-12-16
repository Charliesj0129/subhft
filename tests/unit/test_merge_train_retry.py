"""merge_train.gh_api retries only failures where GitHub cannot have acted on the request."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "merge_train_retry_under_test", Path(__file__).resolve().parents[2] / "scripts" / "ops" / "merge_train.py"
)
assert _SPEC is not None and _SPEC.loader is not None
MOD = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = MOD
_SPEC.loader.exec_module(MOD)

CONNECT_FAIL = subprocess.CompletedProcess([], 1, stdout="", stderr="error connecting to api.github.com\ncheck")
OK = subprocess.CompletedProcess([], 0, stdout='{"ok": true}', stderr="")
HTTP_422 = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 422: expected_head_sha mismatch")
TIMEOUT = subprocess.TimeoutExpired("gh", 60)


def _script(monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]) -> list[list[str]]:
    calls: list[list[str]] = []
    queue = list(outcomes)

    def fake_run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(MOD.subprocess, "run", fake_run)
    return calls


def test_a_connection_failure_is_retried_until_it_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _script(monkeypatch, [CONNECT_FAIL, CONNECT_FAIL, OK])
    slept: list[float] = []
    assert MOD.gh_api("GET", "/repos/o/r/pulls/1", sleep=slept.append) == {"ok": True}
    assert len(calls) == 3
    assert slept == [2.0, 4.0]


def test_a_put_is_retried_after_a_connection_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _script(monkeypatch, [CONNECT_FAIL, OK])
    assert MOD.gh_api("PUT", "/repos/o/r/pulls/1/update-branch", {"expected_head_sha": "a" * 40}, sleep=lambda _: None)
    assert len(calls) == 2


def test_retries_are_bounded_and_then_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = len(MOD.GH_RETRY_DELAYS_SECONDS) + 1
    calls = _script(monkeypatch, [CONNECT_FAIL] * attempts)
    with pytest.raises(MOD.ApiError, match="error connecting"):
        MOD.gh_api("GET", "/repos/o/r/pulls/1", sleep=lambda _: None)
    assert len(calls) == attempts


def test_an_http_error_is_an_answer_and_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _script(monkeypatch, [HTTP_422, OK])
    with pytest.raises(MOD.ApiError, match="422"):
        MOD.gh_api("PUT", "/repos/o/r/pulls/1/update-branch", {"expected_head_sha": "a" * 40}, sleep=lambda _: None)
    assert len(calls) == 1


def test_a_timed_out_get_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _script(monkeypatch, [TIMEOUT, OK])
    assert MOD.gh_api("GET", "/repos/o/r/pulls/1", sleep=lambda _: None) == {"ok": True}
    assert len(calls) == 2


def test_a_timed_out_put_is_not_retried_because_it_may_have_arrived(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _script(monkeypatch, [TIMEOUT, OK])
    with pytest.raises(MOD.ApiError):
        MOD.gh_api("PUT", "/repos/o/r/pulls/1/update-branch", {"expected_head_sha": "a" * 40}, sleep=lambda _: None)
    assert len(calls) == 1
