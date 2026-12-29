"""The platform's own record of which order each broker id belonged to outlives the order.

``order_id_map.jsonl`` drops the ids of finished orders so that a reused id cannot claim a
live report. The fills a crash loses are mostly those very orders' last ones, so boot
recovery reads the owner of a listed deal from ``order_attribution.jsonl`` instead.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hft_platform.core import timebase
from tests.unit.test_order_id_map_ttl_aba import _make_adapter, _read_jsonl


def _finished(tmp_path: Path) -> Path:
    path = tmp_path / "order_id_map.jsonl"
    adapter = _make_adapter(path)
    adapter._set_order_id_mapping("v0001", "s1:1", source="test")
    adapter._set_order_id_mapping("v0002", "s2:2", source="test")
    adapter._mark_order_id_terminal("s1:1")
    adapter.persist_order_id_map()
    return path


def test_a_finished_order_keeps_its_owner_but_claims_no_live_report(tmp_path: Path) -> None:
    path = _finished(tmp_path)
    assert [row["k"] for row in _read_jsonl(path)] == ["v0002"]
    after = _make_adapter(path)
    after._load_order_attribution()
    after._load_order_id_map()
    assert after.order_id_map == {"v0002": "s2:2"}
    assert after.durable_order_records() == {"v0001": "s1:1", "v0002": "s2:2"}


def test_a_second_crash_before_the_repair_still_finds_the_owner(tmp_path: Path) -> None:
    path = _finished(tmp_path)
    for _ in range(2):
        adapter = _make_adapter(path)
        adapter._load_order_attribution()
        adapter._load_order_id_map()
        adapter.persist_order_id_map()
    assert adapter.durable_order_records()["v0001"] == "s1:1"


def test_a_reused_id_belongs_to_the_newer_order(tmp_path: Path) -> None:
    adapter = _make_adapter(_finished(tmp_path))
    adapter._load_order_attribution()
    adapter.order_id_map["v0001"] = "s3:9"
    assert adapter.durable_order_records()["v0001"] == "s3:9"
    adapter.persist_order_id_map()
    assert adapter._order_attribution["v0001"][0] == "s3:9"


def test_an_id_older_than_the_limit_is_forgotten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _finished(tmp_path)
    adapter = _make_adapter(path)
    adapter._load_order_attribution()
    later = timebase.now_ns() + 25 * 3600 * 1_000_000_000
    monkeypatch.setattr(timebase, "now_ns", lambda: later)
    adapter.persist_order_id_map()
    assert adapter.durable_order_records() == {}


def test_a_damaged_line_costs_only_itself_and_a_damaged_file_only_the_evidence(tmp_path: Path) -> None:
    path = _finished(tmp_path)
    records = tmp_path / "order_attribution.jsonl"
    records.write_text("{broken\n[1]\n" + json.dumps({"k": "v1", "v": "s:1", "t_ns": 1}) + "\n")
    adapter = _make_adapter(path)
    adapter._load_order_attribution()
    assert adapter.durable_order_records() == {"v1": "s:1"}

    records.unlink()
    records.mkdir()
    adapter = _make_adapter(path)
    adapter._load_order_attribution()
    adapter._set_order_id_mapping("v0003", "s1:3", source="test")
    adapter.persist_order_id_map()
    assert "v0003" in [row["k"] for row in _read_jsonl(path)], "the map itself is still written"
