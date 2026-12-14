"""Branch test for order/deadletter.py: read_all stops opening files at the limit."""

from __future__ import annotations

import builtins
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from hft_platform.order.deadletter import DeadLetterEntry, DeadLetterQueue


def _entry(order_id: str) -> DeadLetterEntry:
    return DeadLetterEntry(
        timestamp_ns=1,
        order_id=order_id,
        strategy_id="r47",
        symbol="TMFL6",
        side="BUY",
        price=215_000_000,
        qty=1,
        reason="rate_limit",
        error_message="limit",
    )


def _write_dlq_file(path: Path, order_ids: list[str]) -> None:
    path.write_text("".join(json.dumps(_entry(oid).to_dict()) + "\n" for oid in order_ids))


def test_read_all_stops_opening_older_files_once_limit_is_reached(tmp_path):
    _write_dlq_file(tmp_path / "dlq_200.jsonl", ["new_1", "new_2"])
    _write_dlq_file(tmp_path / "dlq_100.jsonl", ["old_1", "old_2"])
    with patch("hft_platform.order.deadletter.MetricsRegistry") as registry:
        registry.get.return_value = MagicMock()
        dlq = DeadLetterQueue(dlq_dir=str(tmp_path))

    opened: list[str] = []
    real_open = builtins.open

    def _spy_open(file, *args, **kwargs):
        opened.append(Path(file).name)
        return real_open(file, *args, **kwargs)

    with patch("hft_platform.order.deadletter.open", _spy_open, create=True):
        entries = dlq.read_all(limit=2)

    assert [e.order_id for e in entries] == ["new_1", "new_2"]
    assert opened == ["dlq_200.jsonl"]


def test_read_all_reads_next_file_when_first_is_short_of_limit(tmp_path):
    _write_dlq_file(tmp_path / "dlq_200.jsonl", ["new_1"])
    _write_dlq_file(tmp_path / "dlq_100.jsonl", ["old_1", "old_2"])
    with patch("hft_platform.order.deadletter.MetricsRegistry") as registry:
        registry.get.return_value = MagicMock()
        dlq = DeadLetterQueue(dlq_dir=str(tmp_path))

    entries = dlq.read_all(limit=2)

    assert [e.order_id for e in entries] == ["new_1", "old_1"]
