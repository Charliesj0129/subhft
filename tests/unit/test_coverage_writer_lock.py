"""Make targets that share pytest-cov shards must serialize per checkout."""

from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("target", ["test", "test-all", "test-collect", "coverage", "coverage-html", "test-unit-ci"])
def test_coverage_writer_refuses_busy_checkout_and_runs_after_unlock(tmp_path: Path, target: str) -> None:
    makefile = Path(__file__).resolve().parents[2] / "Makefile"
    stub = tmp_path / "uv"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> calls\n')
    stub.chmod(0o700)
    env = {"PATH": f"{tmp_path}:{os.defpath}"}
    command = ["make", "-f", str(makefile), target]
    directory = os.open(tmp_path, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        blocked = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, timeout=5)
        assert blocked.returncode != 0
        assert not (tmp_path / "calls").exists()
    finally:
        os.close(directory)
    subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, timeout=5, check=True)
    assert (tmp_path / "calls").read_text().startswith("run pytest tests/")
