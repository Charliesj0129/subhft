"""Branch gaps in OrphanedFillDLQ: quarantine tracking bound, backup name exhaustion and tolerant loading."""

from __future__ import annotations

import os
from typing import Any

import hft_platform.execution.fill_dlq as fill_dlq_module
from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.execution.fill_dlq import OrphanedFillDLQ


def _fill(fill_id: str) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        account_id="A1",
        order_id=f"ORD-{fill_id}",
        strategy_id="UNKNOWN",
        symbol="TMFK6",
        side=Side.BUY,
        qty=1,
        price=200_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=10_000,
        match_ts_ns=1_000,
    )


def _sidecar_lines(dlq: OrphanedFillDLQ) -> list[str]:
    with open(dlq._persist_path + ".unserializable", encoding="utf-8") as handle:
        return handle.read().splitlines()


def test_quarantine_tracking_is_bounded_and_an_evicted_fill_is_written_again_not_lost(monkeypatch, tmp_path):
    monkeypatch.setattr(fill_dlq_module, "_MAX_QUARANTINE_TRACKED", 2)
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    first, second, third = _fill("F1"), _fill("F2"), _fill("F3")

    durable = dlq._quarantine([first, second, third])

    assert durable is True
    assert list(dlq._quarantined_ids.values()) == [second, third]
    assert len(_sidecar_lines(dlq)) == 3

    dlq._quarantine([first])

    assert len(_sidecar_lines(dlq)) == 4
    assert "F1" in _sidecar_lines(dlq)[-1]


def test_quarantine_does_not_rewrite_a_fill_that_is_still_tracked(tmp_path):
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    fill = _fill("F1")

    dlq._quarantine([fill])
    dlq._quarantine([fill])

    assert len(_sidecar_lines(dlq)) == 1


def _backup_names(path: str, stamp: int) -> list[str]:
    return [f"{path}.bak.{stamp}"] + [f"{path}.bak.{stamp}.{n}" for n in range(1, 100)]


def test_previous_main_file_is_not_replaced_when_every_backup_name_is_taken(monkeypatch, tmp_path):
    monkeypatch.setattr(fill_dlq_module.timebase, "now_ns", lambda: 555)
    path = str(tmp_path / "dlq.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("main\n")
    for name in _backup_names(path, 555):
        with open(name, "w", encoding="utf-8") as handle:
            handle.write("older backup\n")

    kept = OrphanedFillDLQ._keep_previous_main_file(path)

    assert kept is False
    backups = sorted(p for p in os.listdir(tmp_path) if ".bak." in p)
    assert len(backups) == 100
    for name in _backup_names(path, 555):
        with open(name, encoding="utf-8") as handle:
            assert handle.read() == "older backup\n"


def test_previous_main_file_is_hard_linked_to_the_first_free_backup_name(monkeypatch, tmp_path):
    monkeypatch.setattr(fill_dlq_module.timebase, "now_ns", lambda: 555)
    path = str(tmp_path / "dlq.jsonl")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("main\n")
    with open(f"{path}.bak.555", "w", encoding="utf-8") as handle:
        handle.write("older backup\n")

    kept = OrphanedFillDLQ._keep_previous_main_file(path)

    assert kept is True
    with open(f"{path}.bak.555.1", encoding="utf-8") as handle:
        assert handle.read() == "main\n"
    with open(f"{path}.bak.555", encoding="utf-8") as handle:
        assert handle.read() == "older backup\n"


def _persisted_file(tmp_path: Any, fill_ids: list[str]) -> str:
    source = OrphanedFillDLQ(persist_path=str(tmp_path / "source.jsonl"))
    for fill_id in fill_ids:
        source.add(_fill(fill_id))
    written, failed = source.persist()
    assert (written, failed) == (len(fill_ids), 0)
    return source._persist_path


def test_load_skips_blank_lines_without_counting_them_as_corrupt(tmp_path):
    path = _persisted_file(tmp_path, ["F1", "F2"])
    with open(path, "rb") as handle:
        first, second = handle.read().splitlines(keepends=True)
    with open(path, "wb") as handle:
        handle.write(first + b"\n   \n" + second)
    dlq = OrphanedFillDLQ(persist_path=path)

    loaded, skipped = dlq.load()

    assert (loaded, skipped) == (2, 0)
    assert dlq.count == 2
    assert dlq._unparsed_rows == []


def test_load_keeps_a_json_line_that_is_not_an_object_as_an_unparsed_row(tmp_path):
    path = _persisted_file(tmp_path, ["F1"])
    with open(path, "ab") as handle:
        handle.write(b"[1, 2]\n")
    dlq = OrphanedFillDLQ(persist_path=path)

    loaded, skipped = dlq.load()

    assert (loaded, skipped) == (1, 1)
    assert dlq.count == 1
    assert dlq._unparsed_rows == [b"[1, 2]\n"]


def test_persist_reports_a_retained_unparsed_row_as_failed_and_keeps_the_good_fill(tmp_path):
    path = _persisted_file(tmp_path, ["F1"])
    with open(path, "ab") as handle:
        handle.write(b'"not a fill"\n')
    dlq = OrphanedFillDLQ(persist_path=path)
    dlq.load()

    written, failed = dlq.persist()

    assert (written, failed) == (1, 1)
    with open(path, "rb") as handle:
        content = handle.read()
    assert b'"not a fill"' in content
    assert b"F1" in content
