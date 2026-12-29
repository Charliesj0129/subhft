"""Tests for WAL disk pressure policy (WU-05)."""

import os
import tempfile
from unittest.mock import MagicMock, patch

from hft_platform.recorder import wal, wal_first


class TestWALPolicy:
    def test_default_halt(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HFT_WAL_DISK_PRESSURE_POLICY", None)
            with patch("hft_platform.recorder.wal.MetricsRegistry") as m:
                m.get.return_value = MagicMock()
                assert wal.WALWriter(tempfile.mkdtemp())._disk_pressure_policy == "halt"

        assert wal_first.WALBatchWriter is wal.WALBatchWriter, "the module was loaded again; later tests see two copies"
