"""scripts/local_settings.py merges into one checkout's settings.local.json and puts the old file back."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import local_settings


def _write(path: Path, data: dict) -> Path:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data))
    return path


@pytest.fixture()
def diet(tmp_path: Path) -> Path:
    return _write(tmp_path / "diet.json", {"disableClaudeAiConnectors": True})


def test_apply_keeps_other_keys_and_revert_restores_the_file(tmp_path, diet):
    before = {"permissions": {"allow": ["Bash(ls:*)"]}}
    local = _write(tmp_path / ".claude/settings.local.json", before)
    assert local_settings.apply(str(tmp_path), str(diet)) == before | {"disableClaudeAiConnectors": True}
    local_settings.revert(str(tmp_path))
    assert json.loads(local.read_text()) == before


def test_revert_removes_a_file_that_was_not_there_before(tmp_path, diet):
    local_settings.apply(str(tmp_path), str(diet))
    local_settings.revert(str(tmp_path))
    assert list((tmp_path / ".claude").iterdir()) == []


def test_a_second_apply_is_refused_so_the_backup_survives(tmp_path, diet):
    local_settings.apply(str(tmp_path), str(diet))
    with pytest.raises(SystemExit, match="revert first"):
        local_settings.apply(str(tmp_path), str(diet))
