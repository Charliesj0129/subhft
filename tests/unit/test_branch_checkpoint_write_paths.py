"""Branch gaps in PositionCheckpointWriter.write_checkpoint: a bare filename and a rename that fails."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import hft_platform.execution.checkpoint as checkpoint_module
from hft_platform.execution.checkpoint import PositionCheckpointWriter


def _store(net_qty: int = 2) -> SimpleNamespace:
    position = SimpleNamespace(
        symbol="TMFK6",
        net_qty=net_qty,
        avg_price_scaled=200_000_000,
        realized_pnl_scaled=0,
        fees_scaled=0,
    )
    return SimpleNamespace(snapshot_checkpoint_state=lambda: ({"A1:S1:TMFK6": position}, {}, 0, 0))


def test_checkpoint_with_a_bare_filename_is_written_in_the_working_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    writer = PositionCheckpointWriter(_store(), path="ckpt.json", trading_date_provider=lambda: "20260105")

    written = writer.write_checkpoint()

    assert written == "ckpt.json"
    loaded = PositionCheckpointWriter.load_checkpoint("ckpt.json")
    assert loaded is not None
    assert loaded["positions"]["A1:S1:TMFK6"]["net_qty"] == 2
    assert sorted(os.listdir(tmp_path)) == ["ckpt.json"]


def test_failed_rename_propagates_the_error_and_leaves_the_previous_checkpoint_intact(monkeypatch, tmp_path):
    path = str(tmp_path / "state" / "ckpt.json")
    writer = PositionCheckpointWriter(_store(net_qty=2), path=path, trading_date_provider=lambda: "20260105")
    writer.write_checkpoint()
    previous = PositionCheckpointWriter.load_checkpoint(path)
    assert previous is not None

    def rename_after_the_temp_file_vanished(src: str, dst: str) -> None:
        os.unlink(src)
        raise OSError("rename failed after the temp file vanished")

    newer = PositionCheckpointWriter(_store(net_qty=9), path=path, trading_date_provider=lambda: "20260105")
    with monkeypatch.context() as scoped:
        scoped.setattr(checkpoint_module.os, "rename", rename_after_the_temp_file_vanished)
        with pytest.raises(OSError, match="rename failed"):
            newer.write_checkpoint()

    assert PositionCheckpointWriter.load_checkpoint(path) == previous
    assert sorted(os.listdir(tmp_path / "state")) == ["ckpt.json"]
