"""Operator stops: what a token covers, and what counts as a latch record."""

from __future__ import annotations

import json
import os

import pytest

from hft_platform.risk import kill_switch, latch_presence, latch_record, manual_latches


def test_one_token_covers_every_present_kill_switch_file() -> None:
    first = {"a": {"reason": "one"}, "b": {"reason": "two"}}
    changed = {"a": {"reason": "one"}, "b": {"reason": "three"}}
    token = kill_switch._token_of(first)
    assert isinstance(token, str) and token
    assert token != kill_switch._token_of(changed)
    assert token != kill_switch._token_of({"a": {"reason": "one"}})


def test_a_pipe_holding_a_valid_record_is_not_a_latch_record(tmp_path) -> None:
    path = tmp_path / "latch"
    os.mkfifo(path)
    keep_open = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = os.open(path, os.O_WRONLY)
        os.write(writer, json.dumps({"reason": "stop"}).encode())
        os.close(writer)
        with pytest.raises(ValueError, match="regular latch file"):
            latch_record.read_record(path)
    finally:
        os.close(keep_open)


def test_an_unreadable_parent_directory_reads_as_latch_present(tmp_path, monkeypatch) -> None:
    missing = tmp_path / "gone" / "latch"
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if str(path) == str(tmp_path / "gone"):
            raise PermissionError(path)
        return real_lstat(path, *args, **kwargs)

    assert latch_presence.latch_present(missing) is False
    monkeypatch.setattr(os, "lstat", lstat)
    assert latch_presence.latch_present(missing) is True


def test_a_damaged_manual_latch_yields_no_snapshot(tmp_path) -> None:
    path = tmp_path / f"{manual_latches.DAILY_LOSS}.json"
    path.write_text(json.dumps({"latch": manual_latches.DAILY_LOSS, "reason": "loss"}), encoding="utf-8")
    assert manual_latches.snapshot(manual_latches.DAILY_LOSS, tmp_path) is None
