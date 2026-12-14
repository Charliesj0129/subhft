"""A crash-truncated sidecar must not swallow the next recovery record."""

from unittest.mock import patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


@pytest.mark.parametrize("prior", [b"partial-record", b"complete-record\n"])
def test_quarantine_restart_separates_prior_sidecar_tail(tmp_path, prior):
    path = tmp_path / "dlq.jsonl"
    sidecar = tmp_path / "dlq.jsonl.unserializable"
    sidecar.write_bytes(prior)
    fill = FillEvent(
        fill_id="new-fill",
        account_id="test",
        order_id="order",
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=10000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    dlq = OrphanedFillDLQ(persist_path=str(path))

    assert dlq._quarantine([fill])
    assert sidecar.read_bytes() == prior + b"\n" + repr(fill).encode() + b"\n"


def test_dlq_load_unreadable_path_never_replaces_previous_file(tmp_path):
    path = tmp_path / "dlq.jsonl"
    original = b"unread-existing-record\n"
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(persist_path=str(path))

    with patch("hft_platform.execution.fill_dlq.os.path.exists", return_value=False):
        with patch("builtins.open", side_effect=PermissionError("unreadable")):
            assert dlq.load() == (0, 0)

    assert dlq.persist() == (0, 1)
    assert path.read_bytes() == original
