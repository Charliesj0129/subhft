"""Residual coverage for alpha.evidence: root resolution without a checkout and blank ledger lines."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hft_platform.alpha import evidence
from hft_platform.alpha.evidence import EVIDENCE_ROOT_ENV, EvidenceRootError, evidence_root
from hft_platform.alpha.paths import RepoRootNotFoundError


def _no_checkout() -> Path:
    raise RepoRootNotFoundError("no checkout")


def test_evidence_root_without_a_checkout_is_the_resolved_env_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "ev" / ".." / "evidence"
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(target))
    monkeypatch.setattr(evidence, "repo_root", _no_checkout)
    assert evidence_root(required=True) == (tmp_path / "evidence").resolve()


def test_evidence_root_inside_a_checkout_is_refused_but_only_when_one_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside = tmp_path / "checkout" / "evidence"
    monkeypatch.setenv(EVIDENCE_ROOT_ENV, str(inside))
    monkeypatch.setattr(evidence, "repo_root", lambda: tmp_path / "checkout")
    with pytest.raises(EvidenceRootError, match="inside the repository"):
        evidence_root(required=True)
    monkeypatch.setattr(evidence, "repo_root", _no_checkout)
    assert evidence_root(required=True) == inside.resolve()


def test_read_jsonl_skips_blank_lines_and_keeps_record_order(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    first = {"schema": "s.v1", "n": 1}
    second = {"schema": "s.v1", "n": 2}
    path.write_text(
        json.dumps(first) + "\n\n   \n" + json.dumps(second) + "\n",
        encoding="utf-8",
    )
    assert list(evidence._read_jsonl(path, "s.v1")) == [first, second]


def test_read_jsonl_reports_the_line_number_after_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    path.write_text("\n" + json.dumps({"schema": "other"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r":2: not a s.v1 record"):
        list(evidence._read_jsonl(path, "s.v1"))
