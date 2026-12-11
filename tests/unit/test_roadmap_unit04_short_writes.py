"""Partial DLQ writes must never be reported as complete durable copies."""

import builtins
import os
from unittest.mock import patch

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


def _fill():
    return FillEvent(
        fill_id="synthetic-fill",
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


class _ShortWriter:
    def __init__(self, wrapped):
        self.wrapped = wrapped

    def __enter__(self):
        self.wrapped.__enter__()
        return self

    def __exit__(self, *args):
        return self.wrapped.__exit__(*args)

    def write(self, data):
        return self.wrapped.write(data[:1])

    def __getattr__(self, name):
        return getattr(self.wrapped, name)


@pytest.mark.parametrize("unparsed", [False, True])
def test_dlq_snapshot_short_write_preserves_previous_file(tmp_path, unparsed):
    path = tmp_path / "dlq.jsonl"
    original = b"unparsed-fill\n" if unparsed else b"existing-record\n"
    path.write_bytes(original)
    dlq = OrphanedFillDLQ(persist_path=str(path))
    if unparsed:
        assert dlq.load() == (0, 1)
    dlq.add(_fill())
    real_fdopen = os.fdopen

    def short_fdopen(*args, **kwargs):
        return _ShortWriter(real_fdopen(*args, **kwargs))

    with patch("hft_platform.execution.fill_dlq.os.fdopen", side_effect=short_fdopen):
        assert dlq.persist() == (0, 2 if unparsed else 1)
    assert path.read_bytes() == original
    assert "synthetic-fill" in (tmp_path / "dlq.jsonl.unserializable").read_text()


def test_dlq_quarantine_short_write_is_not_marked_durable(tmp_path):
    path = tmp_path / "dlq.jsonl"
    dlq = OrphanedFillDLQ(persist_path=str(path))
    fill = _fill()
    real_open = builtins.open

    def short_open(file, mode="r", *args, **kwargs):
        opened = real_open(file, mode, *args, **kwargs)
        return _ShortWriter(opened) if str(file).endswith(".unserializable") and mode == "a" else opened

    with patch("builtins.open", side_effect=short_open):
        assert not dlq._quarantine([fill])
    assert id(fill) not in dlq._quarantined_ids
    assert dlq._quarantine([fill])
    assert (tmp_path / "dlq.jsonl.unserializable").read_text() == repr(fill)[:1] + "\n" + repr(fill) + "\n"


def test_dlq_quarantine_exception_after_partial_write_separates_retry(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    fill = _fill()
    real_open = builtins.open

    class FailingWriter(_ShortWriter):
        def write(self, data):
            super().write(data)
            raise ValueError("partial sidecar write")

    def failing_open(file, mode="r", *args, **kwargs):
        opened = real_open(file, mode, *args, **kwargs)
        return FailingWriter(opened) if str(file).endswith(".unserializable") and mode == "a" else opened

    with patch("builtins.open", side_effect=failing_open):
        assert not dlq._quarantine([fill])
    assert dlq._quarantine([fill])
    assert (tmp_path / "dlq.jsonl.unserializable").read_text() == repr(fill)[:1] + "\n" + repr(fill) + "\n"
