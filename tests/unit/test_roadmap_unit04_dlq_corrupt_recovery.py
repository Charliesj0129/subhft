"""Unrecognized persisted fills must not disappear during a later snapshot."""

import builtins
import json
from dataclasses import asdict
from unittest.mock import patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


def test_dlq_persist_preserves_unrecognized_rows_after_load(tmp_path):
    path = tmp_path / "dlq.jsonl"
    original = b'  {"future_schema": "fill"} \nnot-json\n'
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(persist_path=str(path))

    assert dlq.load() == (0, 2)
    assert dlq.persist() == (0, 2)
    assert path.read_bytes() == original
    recovered = OrphanedFillDLQ(persist_path=str(path))
    assert recovered.load() == (0, 2)


def test_dlq_persist_preserves_bad_rows_with_new_fills(tmp_path):
    path = tmp_path / "dlq.jsonl"
    path.write_bytes(b"invalid-record\n")
    dlq = OrphanedFillDLQ(persist_path=str(path))
    assert dlq.load() == (0, 1)
    dlq.add(
        FillEvent(
            fill_id="f1",
            account_id="test",
            order_id="o1",
            strategy_id="UNKNOWN",
            symbol="TEST",
            side=Side.BUY,
            qty=1,
            price=1_000_000,
            fee=0,
            tax=0,
            ingest_ts_ns=1,
            match_ts_ns=1,
        )
    )
    assert dlq.persist() == (1, 1)
    recovered = OrphanedFillDLQ(persist_path=str(path))
    assert recovered.load() == (1, 1)
    assert recovered.drain()[0].fill_id == "f1"
    assert b"invalid-record\n" in path.read_bytes()


def test_dlq_persist_does_not_replace_file_after_read_failure(tmp_path):
    path = tmp_path / "dlq.jsonl"
    original = b"unknown-record\n"
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(persist_path=str(path))
    with patch("builtins.open", side_effect=OSError("read failure")):
        assert dlq.load() == (0, 0)
    assert dlq.persist() == (0, 1)
    assert dlq.last_unrecovered == 1
    assert path.read_bytes() == original


def test_dlq_incomplete_load_quarantines_new_fills(tmp_path):
    path = tmp_path / "dlq.jsonl"
    path.write_bytes(b"unknown-record\n")
    dlq = OrphanedFillDLQ(persist_path=str(path))
    with patch("builtins.open", side_effect=OSError("read failure")):
        assert dlq.load() == (0, 0)
    dlq.add(
        FillEvent(
            fill_id="new-fill",
            account_id="test",
            order_id="order",
            strategy_id="UNKNOWN",
            symbol="TEST",
            side=Side.BUY,
            qty=1,
            price=1_000_000,
            fee=0,
            tax=0,
            ingest_ts_ns=1,
            match_ts_ns=1,
        )
    )
    assert dlq.persist() == (0, 1)
    assert "new-fill" in (tmp_path / "dlq.jsonl.unserializable").read_text()
    assert path.read_bytes() == b"unknown-record\n"


@pytest.mark.parametrize("read_failure", [True, False])
def test_dlq_overflow_after_incomplete_load_preserves_original_file(tmp_path, read_failure):
    path = tmp_path / "dlq.jsonl"
    original = b'{"partially_read":'
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(path))
    if read_failure:
        with patch("builtins.open", side_effect=OSError("read failure")):
            assert dlq.load() == (0, 0)
    else:
        assert dlq.load() == (0, 1)
    first = FillEvent(
        fill_id="evicted-fill",
        account_id="test",
        order_id="order",
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    dlq.add(first)
    dlq.add(first)

    assert path.read_bytes() == original
    assert "evicted-fill" in (tmp_path / "dlq.jsonl.unserializable").read_text()


def test_dlq_overflow_after_complete_record_without_newline_preserves_file(tmp_path):
    path = tmp_path / "dlq.jsonl"
    fill = FillEvent(
        fill_id="existing-fill",
        account_id="test",
        order_id="order",
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    original = json.dumps(asdict(fill)).encode()
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(path))
    assert dlq.load() == (1, 0)
    dlq.add(fill)

    assert path.read_bytes() == original
    assert "existing-fill" in (tmp_path / "dlq.jsonl.unserializable").read_text()


@pytest.mark.parametrize("short_write", [False, True])
def test_dlq_overflow_after_partial_append_failure_preserves_tail(tmp_path, short_write):
    path = tmp_path / "dlq.jsonl"
    dlq = OrphanedFillDLQ(max_size=1, persist_path=str(path))
    fill = FillEvent(
        fill_id="evicted-fill",
        account_id="test",
        order_id="order",
        strategy_id="UNKNOWN",
        symbol="TEST",
        side=Side.BUY,
        qty=1,
        price=1_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )
    real_open = builtins.open

    class PartialWriter:
        def __enter__(self):
            self.file = real_open(path, "ab")
            return self

        def __exit__(self, *_args):
            self.file.close()

        def write(self, data):
            self.file.write(data[:10])
            if short_write:
                return 10
            raise OSError("partial write")

    def fault_open(file, mode="r", *args, **kwargs):
        if file == str(path) and mode == "ab":
            return PartialWriter()
        return real_open(file, mode, *args, **kwargs)

    dlq.add(fill)
    with patch("builtins.open", side_effect=fault_open):
        dlq.add(fill)
    truncated = path.read_bytes()
    assert truncated and not truncated.endswith(b"\n")
    dlq.add(fill)

    assert path.read_bytes() == truncated
    assert "evicted-fill" in (tmp_path / "dlq.jsonl.unserializable").read_text()


def test_dlq_snapshot_failure_reports_unparsed_rows(tmp_path):
    path = tmp_path / "dlq.jsonl"
    path.write_bytes(b"invalid-record\n")
    dlq = OrphanedFillDLQ(persist_path=str(path))
    assert dlq.load() == (0, 1)
    with patch("hft_platform.execution.fill_dlq.os.rename", side_effect=OSError("rename failure")):
        assert dlq.persist() == (0, 1)
    assert path.read_bytes() == b"invalid-record\n"
