"""The evidence root is created once, and imported records are appended once."""

from __future__ import annotations

import pytest

from hft_platform.alpha import evidence
from hft_platform.alpha.evidence import EvidenceWriter, init_root


def test_initialising_an_evidence_root_is_idempotent(tmp_path):
    created = init_root(tmp_path / "evidence")

    assert created == [f"{name}/" for name in evidence.ROOT_LAYOUT] + [".git"]
    assert (tmp_path / "evidence" / ".git").is_dir()
    assert init_root(tmp_path / "evidence") == []


@pytest.fixture
def writer(tmp_path):
    init_root(tmp_path)
    return EvidenceWriter(tmp_path)


def test_legacy_kills_are_archived_once_per_kill_id(writer):
    kills = [{"alpha_id": "a", "kill_id": "k1"}, {"alpha_id": "a", "kill_id": "k1"}, {"alpha_id": "b", "kill_id": "k2"}]

    assert writer.append_legacy_kills(kills) == 2
    assert writer.append_legacy_kills(kills) == 0
    assert [record["kill_id"] for record in writer.read_legacy_kills()] == ["k1", "k2"]


def test_stale_marks_are_recorded_once_per_mark_id(writer):
    mark = {"mark_id": "m1", "run_key": "r1", "defect_id": "d1"}

    assert writer.append_stale_marks([mark]) == 1
    assert writer.append_stale_marks([mark]) == 0
    assert [record["run_key"] for record in writer.read_stale_marks()] == ["r1"]


@pytest.mark.parametrize(
    "append, record",
    [
        ("append_legacy_kills", {"alpha_id": "a"}),
        ("append_stale_marks", {"mark_id": "m", "run_key": "r"}),
    ],
)
def test_an_incomplete_record_is_refused_before_anything_is_written(writer, append, record):
    with pytest.raises(ValueError, match="lacks"):
        getattr(writer, append)([record])

    assert list(writer.read_legacy_kills()) == []
    assert list(writer.read_stale_marks()) == []
