"""latch_present is fail-closed when presence cannot be proven absent.

Only a missing directory entry under a directory that exists proves a latch
absent. When no ancestor of the path can be looked up, presence is unknown and
must read as present (a stop), never as permission to trade.
"""

from __future__ import annotations

import os

from hft_platform.risk import latch_presence
from hft_platform.risk.latch_presence import latch_present


def test_latch_present_reads_empty_path_as_present():
    assert latch_present("") is True


def test_latch_present_reads_as_present_when_no_ancestor_can_be_looked_up(monkeypatch):
    looked_up: list[str] = []

    def always_missing(path):
        looked_up.append(str(path))
        raise FileNotFoundError(path)

    monkeypatch.setattr(latch_presence.os, "lstat", always_missing)

    assert latch_present("/a/b/latch.json") is True
    assert looked_up == ["/a/b/latch.json", "/a/b", "/a", "/"]


def test_latch_present_reads_missing_file_in_existing_directory_as_absent(tmp_path):
    assert latch_present(tmp_path / "daily_loss.json") is False


def test_latch_present_reads_dangling_symlink_as_present(tmp_path):
    link = tmp_path / "daily_loss.json"
    os.symlink(tmp_path / "target_that_does_not_exist", link)

    assert latch_present(link) is True


def test_latch_present_reads_a_file_where_a_directory_should_be_as_present(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")

    assert latch_present(blocker / "daily_loss.json") is True
