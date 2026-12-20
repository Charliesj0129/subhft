"""Coverage tests for hft_platform.ops.config_snapshot."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hft_platform.ops import config_snapshot


def test_yaml_hash_marks_a_missing_file_instead_of_failing(tmp_path: Path) -> None:
    missing = str(tmp_path / "absent.yaml")

    digest = config_snapshot._compute_yaml_hash([missing])

    expected = hashlib.sha256(f"MISSING:{missing}".encode()).hexdigest()[:16]
    assert digest == expected


def test_yaml_hash_differs_between_missing_and_present_content(tmp_path: Path) -> None:
    present = tmp_path / "a.yaml"
    present.write_bytes(b"x: 1\n")

    with_content = config_snapshot._compute_yaml_hash([str(present)])
    without = config_snapshot._compute_yaml_hash([str(tmp_path / "gone.yaml")])

    assert with_content == hashlib.sha256(b"x: 1\n").hexdigest()[:16]
    assert with_content != without


def test_git_sha_prefers_build_time_env_and_abbreviates_to_seven(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GIT_SHA", "  0123456789abcdef  ")

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("subprocess must not run when HFT_GIT_SHA is baked")

    monkeypatch.setattr(config_snapshot.subprocess, "run", boom)

    assert config_snapshot._get_git_sha() == "0123456"


@pytest.mark.parametrize("env_value", ["", "unknown", "   "])
def test_git_sha_falls_back_to_git_when_env_is_blank_or_unknown(
    monkeypatch: pytest.MonkeyPatch, env_value: str
) -> None:
    monkeypatch.setenv("HFT_GIT_SHA", env_value)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="abc1234\n")

    monkeypatch.setattr(config_snapshot.subprocess, "run", fake_run)

    assert config_snapshot._get_git_sha() == "abc1234"
    assert calls == [["git", "rev-parse", "--short", "HEAD"]]


def test_git_sha_is_unknown_when_git_returns_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_GIT_SHA", raising=False)
    monkeypatch.setattr(
        config_snapshot.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=128, stdout="fatal")
    )

    assert config_snapshot._get_git_sha() == "unknown"


@pytest.mark.parametrize("exc", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 5), OSError("denied")])
def test_git_sha_is_unknown_when_git_cannot_run(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    monkeypatch.delenv("HFT_GIT_SHA", raising=False)

    def fake_run(*_a: object, **_k: object) -> None:
        raise exc

    monkeypatch.setattr(config_snapshot.subprocess, "run", fake_run)

    assert config_snapshot._get_git_sha() == "unknown"
