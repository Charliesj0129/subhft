"""Coverage tests for hft_platform.ops.release_audit fail-closed branches."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hft_platform.ops import release_audit


@pytest.mark.parametrize("record", [None, release_audit.UNREADABLE_TOKEN])
def test_token_for_unreadable_record_is_the_shared_unreadable_token(record: object) -> None:
    assert release_audit.token_for(record) == release_audit.UNREADABLE_TOKEN


def test_token_for_readable_record_is_stable_short_hex_and_changes_with_content() -> None:
    first = release_audit.token_for({"reason": "a", "ts": 1})
    same = release_audit.token_for({"ts": 1, "reason": "a"})
    other = release_audit.token_for({"reason": "b", "ts": 1})

    assert first == same
    assert len(first) == 12
    assert first != other
    assert first != release_audit.UNREADABLE_TOKEN


@pytest.mark.parametrize("actor", ["", "   ", None, 7])
def test_append_rejects_missing_actor_before_touching_the_audit_file(tmp_path: Path, actor: object) -> None:
    audit_path = tmp_path / "audit" / "release.jsonl"

    with pytest.raises(ValueError, match="needs an actor"):
        release_audit.append(audit_path, event="release", actor=actor, reason="ok", removed={"a": 1})

    assert not audit_path.exists()
    assert not audit_path.parent.exists()


def test_append_writes_one_json_line_per_release(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit" / "release.jsonl"

    release_audit.append(audit_path, event="release", actor="alice", reason="fixed", removed={"a": 1}, extra="x")
    release_audit.append(audit_path, event="release", actor="bob", reason="again", removed=None)

    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["actor"] == "alice"
    assert first["removed"] == {"a": 1}
    assert first["extra"] == "x"
    assert json.loads(lines[1])["actor"] == "bob"


@pytest.mark.parametrize("reason", ["", "  "])
def test_check_release_rejects_blank_reason(reason: str) -> None:
    with pytest.raises(ValueError, match="needs a reason"):
        release_audit.check_release(current_token="abc", given_token="abc", reason=reason)


def test_check_release_rejects_stale_token() -> None:
    with pytest.raises(ValueError, match="does not match the current latch"):
        release_audit.check_release(current_token="abc", given_token="old", reason="why")
