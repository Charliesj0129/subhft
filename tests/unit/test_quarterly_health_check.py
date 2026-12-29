"""scripts/quarterly_health_check.py: a disk whose error count is missing has not passed."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import quarterly_health_check  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path


def _status(monkeypatch: pytest.MonkeyPatch, content: str) -> str:
    real_exists, real_read = Path.exists, Path.read_text
    monkeypatch.setattr(quarterly_health_check.subprocess, "run", lambda *_, **__: None)
    monkeypatch.setattr(Path, "exists", lambda p: p.name == "smartmon.prom" or real_exists(p))
    monkeypatch.setattr(
        Path, "read_text", lambda p, *a, **k: content if p.name == "smartmon.prom" else real_read(p, *a, **k)
    )
    return str(quarterly_health_check.check_smart().status)


def test_a_missing_sector_count_is_not_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    disk = 'smartmon_reallocated_sectors{disk="/dev/sd%s"} %d\n'

    assert _status(monkeypatch, "smartmon_up 1\n") == "WARN"
    assert _status(monkeypatch, disk % ("a", 0)) == "PASS"
    assert _status(monkeypatch, disk % ("a", 0) + disk % ("b", 500)) == "FAIL"
