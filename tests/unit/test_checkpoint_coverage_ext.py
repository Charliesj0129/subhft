"""Extended coverage tests for execution/checkpoint.py — uncovered error paths."""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.execution.checkpoint import (
    PositionCheckpointWriter,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_store(positions=None, recovery=None):
    store = MagicMock()
    store.snapshot_checkpoint_state.side_effect = lambda: (
        *store.snapshot_positions_with_recovery(),
        store._peak_equity_scaled,
        store._total_realized_pnl_scaled,
    )
    store._peak_equity_scaled = 1000
    store._total_realized_pnl_scaled = 500

    pos_dict = {}
    if positions:
        for key, data in positions.items():
            pos = MagicMock()
            pos.symbol = data["symbol"]
            pos.net_qty = data["net_qty"]
            pos.avg_price_scaled = data.get("avg_price_scaled", 100000)
            pos.realized_pnl_scaled = data.get("realized_pnl_scaled", 0)
            pos.fees_scaled = data.get("fees_scaled", 0)
            pos_dict[key] = pos

    store.snapshot_positions.return_value = pos_dict
    store._recovery_positions = recovery or {}
    store.snapshot_positions_with_recovery.return_value = (pos_dict, recovery or {})
    return store


# ---------------------------------------------------------------------------
# checkpoint codec (msgspec via hft_platform.utils.jsonfast) — no orjson needed
# ---------------------------------------------------------------------------


class TestCheckpointCodec:
    def test_write_then_load_round_trips_with_the_msgspec_codec(self, tmp_path):
        """Verify checkpoint write/load round-trips (the SHA-256 verifies on reload)."""
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store(positions={"acc:strat:SYM": {"symbol": "SYM", "net_qty": 10, "avg_price_scaled": 50000}})
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=60)
        writer.write_checkpoint()

        loaded = PositionCheckpointWriter.load_checkpoint(ckpt_path)
        assert loaded is not None
        assert loaded["positions"]["acc:strat:SYM"]["net_qty"] == 10
        assert loaded["positions"]["acc:strat:SYM"]["avg_price_scaled"] == 50000


# ---------------------------------------------------------------------------
# write_checkpoint — atomic write failure cleanup (lines 189-193)
# ---------------------------------------------------------------------------


class TestWriteCheckpointAtomicFailure:
    def test_cleanup_on_rename_failure(self, tmp_path):
        """When os.rename fails, the temp file should be cleaned up."""
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store(positions={"acc:strat:S": {"symbol": "S", "net_qty": 1}})
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=60)

        original_rename = os.rename

        def failing_rename(src, dst):
            raise OSError("rename failed")

        with patch("os.rename", side_effect=failing_rename):
            with pytest.raises(OSError, match="rename failed"):
                writer.write_checkpoint()

        # The temp file should have been cleaned up
        tmp_files = [f for f in os.listdir(str(tmp_path)) if f.startswith(".ckpt_")]
        assert len(tmp_files) == 0

    def test_cleanup_on_write_failure(self, tmp_path):
        """When the buffered ``f.write`` fails, the temp file should be cleaned up.

        After the 2026-04-28 fix-fd-race refactor, write_checkpoint uses
        ``with os.fdopen(fd, "wb") as f: f.write(...)`` instead of raw
        ``os.write(fd, ...)``. We patch ``os.fdopen`` to return a context
        manager whose ``write`` raises so the failure path is exercised.
        """
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store(positions={"acc:strat:S": {"symbol": "S", "net_qty": 1}})
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=60)

        real_fdopen = os.fdopen

        def failing_fdopen(fd, mode, *args, **kwargs):
            real_file = real_fdopen(fd, mode, *args, **kwargs)

            class FailingFile:
                def __enter__(self_inner):
                    return self_inner

                def __exit__(self_inner, exc_type, exc, tb):
                    real_file.close()
                    return False

                def write(self_inner, data):
                    raise OSError("write failed")

                def flush(self_inner):
                    return None

                def fileno(self_inner):
                    return real_file.fileno()

            return FailingFile()

        with patch("hft_platform.execution.checkpoint.os.fdopen", side_effect=failing_fdopen):
            with pytest.raises(OSError, match="write failed"):
                writer.write_checkpoint()

        tmp_files = [f for f in os.listdir(str(tmp_path)) if f.startswith(".ckpt_")]
        assert len(tmp_files) == 0


# ---------------------------------------------------------------------------
# run() loop — exception in write_checkpoint (lines 112-113)
# ---------------------------------------------------------------------------


class TestRunLoopExceptionHandling:
    @pytest.mark.asyncio
    async def test_run_continues_after_write_checkpoint_error(self, tmp_path):
        """run() should log and continue when write_checkpoint raises."""
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store()
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=0.005)

        call_count = 0

        # Stop on the second call rather than after a wall-clock delay. The old
        # version slept 0.15 s and asserted `call_count >= 2`, betting that a
        # 0.005 s loop got scheduled at least twice in that window — a bet the
        # event loop loses whenever the machine is loaded (it failed under a
        # parallel run on 2026-07-26). Counting the calls tests the same
        # behaviour ("the loop survives a raising snapshot") with no clock in it.
        def failing_snapshot():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("simulated write failure")
            writer.running = False
            return ({}, {})

        # Use the store's snapshot method to cause write_checkpoint to fail
        store.snapshot_positions_with_recovery = failing_snapshot

        await asyncio.wait_for(writer.run(), timeout=5.0)

        # Should have survived the exception and eventually stopped
        assert writer.running is False
        # At least the failing call + one successful call
        assert call_count >= 2


# ---------------------------------------------------------------------------
# Recovery positions — missing symbol key fallback (line 150)
# ---------------------------------------------------------------------------


class TestRecoveryPositionSymbolFallback:
    def test_recovery_position_uses_key_split_for_symbol(self, tmp_path):
        """Recovery position with no 'symbol' key derives symbol from the key."""
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store(
            recovery={
                "acc:strat:DERIVED_SYM": {
                    "net_qty": 2,
                    "avg_price_scaled": 0,
                    "realized_pnl_scaled": 0,
                    "fees_scaled": 0,
                    # Note: no "symbol" key
                }
            }
        )
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=60)
        writer.write_checkpoint()

        with open(ckpt_path, "rb") as f:
            data = json.loads(f.read())
        pos = data["positions"]["acc:strat:DERIVED_SYM"]
        assert pos["symbol"] == "DERIVED_SYM"
        assert pos["net_qty"] == 2

    def test_recovery_position_does_not_overwrite_live_position(self, tmp_path):
        """Recovery position should not overwrite a live position with same key."""
        ckpt_path = str(tmp_path / "ckpt.json")
        store = _make_store(
            positions={"acc:strat:SYM": {"symbol": "SYM", "net_qty": 5, "avg_price_scaled": 100000}},
            recovery={
                "acc:strat:SYM": {
                    "symbol": "SYM",
                    "net_qty": 3,
                    "avg_price_scaled": 50000,
                }
            },
        )
        writer = PositionCheckpointWriter(store, path=ckpt_path, interval_s=60)
        with open(ckpt_path, "w") as f:
            f.write("previous checkpoint")
        with pytest.raises(ValueError, match="recovery.*collision"):
            writer.write_checkpoint()
        with open(ckpt_path) as f:
            assert f.read() == "previous checkpoint"


# ---------------------------------------------------------------------------
# PositionCheckpointWriter.__init__ — env var defaults
# ---------------------------------------------------------------------------


class TestCheckpointInitDefaults:
    def test_defaults_from_env_vars(self, monkeypatch, tmp_path):
        """Constructor picks up env var defaults."""
        monkeypatch.setenv("HFT_POSITION_CHECKPOINT_PATH", str(tmp_path / "env.json"))
        monkeypatch.setenv("HFT_CHECKPOINT_INTERVAL_S", "120")
        store = _make_store()
        writer = PositionCheckpointWriter(store)
        assert writer._path == str(tmp_path / "env.json")
        assert writer._interval_s == 120.0

    def test_explicit_params_override_env(self, monkeypatch, tmp_path):
        """Explicit constructor params override env vars."""
        monkeypatch.setenv("HFT_POSITION_CHECKPOINT_PATH", "/should/not/use")
        monkeypatch.setenv("HFT_CHECKPOINT_INTERVAL_S", "999")
        store = _make_store()
        writer = PositionCheckpointWriter(store, path=str(tmp_path / "explicit.json"), interval_s=30)
        assert writer._path == str(tmp_path / "explicit.json")
        assert writer._interval_s == 30.0


# ---------------------------------------------------------------------------
# load_checkpoint — stale tmp cleanup with permission error
# ---------------------------------------------------------------------------


class TestLoadCheckpointStaleTmpPermissionError:
    def test_stale_tmp_unlink_oserror_ignored(self, tmp_path):
        """OSError during stale tmp cleanup is silently ignored."""
        ckpt_path = str(tmp_path / "ckpt.json")
        stale = tmp_path / ".ckpt_stale.tmp"
        stale.write_text("stale data")

        with patch("os.unlink", side_effect=OSError("permission denied")):
            result = PositionCheckpointWriter.load_checkpoint(ckpt_path)

        # Should return None (file doesn't exist) without raising
        assert result is None
