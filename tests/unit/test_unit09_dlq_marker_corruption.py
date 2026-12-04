"""Damaged DLQ metadata must not be replayed as an ordinary data row."""

import json
from unittest.mock import MagicMock

import pytest

from hft_platform.recorder._loader_dlq import replay_dlq, write_to_dlq


@pytest.mark.parametrize("change", ["false", "integer", "remove"])
def test_dlq_replay_damaged_metadata_marker_preserves_file(tmp_path, change) -> None:
    svc = MagicMock()
    svc.dlq_dir = str(tmp_path / "dlq")
    svc.archive_dir = str(tmp_path / "archive")
    svc.metrics = None
    (tmp_path / "archive").mkdir()
    write_to_dlq(svc, "orders", [{"id": 1}], "insert_failed")
    source = next((tmp_path / "dlq").glob("*.jsonl"))
    lines = source.read_text().splitlines()
    header = json.loads(lines[0])
    if change == "remove":
        del header["_dlq_meta"]
    else:
        header["_dlq_meta"] = False if change == "false" else 1
    source.write_text(json.dumps(header) + "\n" + "\n".join(lines[1:]) + "\n")

    result = replay_dlq(svc)

    assert result["failed"] == 1
    assert source.exists()
    svc.insert_batch.assert_not_called()
