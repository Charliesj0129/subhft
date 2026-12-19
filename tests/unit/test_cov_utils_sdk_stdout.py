"""Behaviour of isolate_sdk_stdout: fd 1 is redirected unless the operator asks to inherit it."""

from __future__ import annotations

import os
import sys
import types

import pytest
from structlog.testing import capture_logs

from hft_platform.utils import sdk_stdout

DEVNULL_FD = 99


class FdRecorder:
    """Replaces the os module seen by sdk_stdout, so the test never touches the real fd 1."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, dup2_error: Exception | None = None) -> None:
        self.opened: list[tuple[str, int]] = []
        self.dup2_calls: list[tuple[int, int]] = []
        self.closed: list[int] = []
        self._dup2_error = dup2_error
        fake_os = types.SimpleNamespace(
            getenv=os.getenv,
            devnull=os.devnull,
            O_WRONLY=os.O_WRONLY,
            open=self._open,
            dup2=self._dup2,
            close=self._close,
        )
        monkeypatch.setattr(sdk_stdout, "os", fake_os)

    def _open(self, path: str, flags: int) -> int:
        self.opened.append((path, flags))
        return DEVNULL_FD

    def _dup2(self, source: int, target: int) -> int:
        self.dup2_calls.append((source, target))
        if self._dup2_error is not None:
            raise self._dup2_error
        return target

    def _close(self, fd: int) -> None:
        self.closed.append(fd)


def test_default_mode_points_fd_one_at_devnull_and_releases_the_temporary_fd(monkeypatch):
    monkeypatch.delenv("HFT_SDK_STDOUT", raising=False)
    fds = FdRecorder(monkeypatch)

    with capture_logs() as logs:
        applied = sdk_stdout.isolate_sdk_stdout()

    assert applied == "devnull"
    assert fds.opened == [(os.devnull, os.O_WRONLY)]
    assert fds.dup2_calls == [(DEVNULL_FD, 1)]
    assert fds.closed == [DEVNULL_FD]
    assert [(e["event"], e["log_level"]) for e in logs] == [("sdk_stdout_isolated", "info")]
    assert logs[0]["fd"] == 1
    assert logs[0]["target"] == os.devnull


@pytest.mark.parametrize("raw", ["inherit", "INHERIT", "  Inherit  "])
def test_inherit_mode_leaves_fd_one_alone_and_warns(monkeypatch, raw):
    monkeypatch.setenv("HFT_SDK_STDOUT", raw)
    fds = FdRecorder(monkeypatch)

    with capture_logs() as logs:
        applied = sdk_stdout.isolate_sdk_stdout()

    assert applied == "inherit"
    assert fds.opened == []
    assert fds.dup2_calls == []
    assert fds.closed == []
    assert [(e["event"], e["log_level"]) for e in logs] == [("sdk_stdout_inherited", "warning")]


@pytest.mark.parametrize("raw", ["devnull", " DevNull "])
def test_explicit_devnull_value_redirects_without_a_warning(monkeypatch, raw):
    monkeypatch.setenv("HFT_SDK_STDOUT", raw)
    fds = FdRecorder(monkeypatch)

    with capture_logs() as logs:
        applied = sdk_stdout.isolate_sdk_stdout()

    assert applied == "devnull"
    assert fds.dup2_calls == [(DEVNULL_FD, 1)]
    assert [e["event"] for e in logs] == ["sdk_stdout_isolated"]


@pytest.mark.parametrize("raw", ["bogus", "pipe", "none"])
def test_unknown_value_still_closes_fd_one_and_names_the_typo(monkeypatch, raw):
    monkeypatch.setenv("HFT_SDK_STDOUT", raw)
    fds = FdRecorder(monkeypatch)

    with capture_logs() as logs:
        applied = sdk_stdout.isolate_sdk_stdout()

    assert applied == "devnull"
    assert fds.dup2_calls == [(DEVNULL_FD, 1)]
    events = {e["event"]: e for e in logs}
    assert list(events) == ["sdk_stdout_unknown_mode", "sdk_stdout_isolated"]
    assert events["sdk_stdout_unknown_mode"]["value"] == raw
    assert events["sdk_stdout_unknown_mode"]["applied"] == "devnull"
    assert events["sdk_stdout_unknown_mode"]["log_level"] == "warning"


class FlushRaises:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def flush(self) -> None:
        raise self._error


@pytest.mark.parametrize("error", [OSError("broken pipe"), ValueError("I/O operation on closed file")])
def test_a_broken_stdout_does_not_stop_the_redirect(monkeypatch, error):
    monkeypatch.delenv("HFT_SDK_STDOUT", raising=False)
    fds = FdRecorder(monkeypatch)
    monkeypatch.setattr(sys, "stdout", FlushRaises(error))

    applied = sdk_stdout.isolate_sdk_stdout()

    assert applied == "devnull"
    assert fds.dup2_calls == [(DEVNULL_FD, 1)]


def test_the_temporary_fd_is_closed_even_when_dup2_fails(monkeypatch):
    monkeypatch.delenv("HFT_SDK_STDOUT", raising=False)
    fds = FdRecorder(monkeypatch, dup2_error=OSError("bad fd"))

    with pytest.raises(OSError, match="bad fd"):
        sdk_stdout.isolate_sdk_stdout()

    assert fds.closed == [DEVNULL_FD]
