"""Fill dedup window: legacy identities at their exact edges, durable writes, and no fill lost or replayed."""

from __future__ import annotations

import asyncio
import collections
import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.execution import router as router_module
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key
from tests.unit.test_roadmap_unit04_retry_safety import _fill


def _router(path, monkeypatch, *keys: str) -> ExecutionRouter:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(path))
    if keys:
        path.write_text("".join(json.dumps(key) + "\n" for key in keys), encoding="utf-8")
    return ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())


def _at(timestamp: int):
    fill = _fill("deal")
    fill.match_ts_ns = timestamp
    return fill


def _rounded_key(fill, timestamp: int) -> str:
    return (
        f"v3|{len(fill.account_id)}:{fill.account_id}|{fill.symbol}|{fill.order_id}|{fill.side}"
        f"|{fill.price}|{fill.qty}|{timestamp}|{fill.fill_id}"
    )


@pytest.mark.parametrize(
    ("timestamp", "rounded"),
    [(100_000_000_000_000_001, 100_000_000_000_000_000), (9_223_372_036_854_775_807, 9_223_372_036_854_775_808)],
)
def test_a_float_rounded_legacy_key_matches_at_both_ends_of_the_range(
    tmp_path, monkeypatch, timestamp, rounded
) -> None:
    fill = _at(timestamp)
    assert int(float(timestamp)) == rounded
    router = _router(tmp_path / "window", monkeypatch, _rounded_key(fill, rounded))
    assert router._is_legacy_fill_duplicate(fill) is True


def test_bare_legacy_ids_cover_only_fills_before_the_load_and_before_the_deadline(tmp_path, monkeypatch) -> None:
    router = _router(tmp_path / "window", monkeypatch, "deal")
    boundary = router._legacy_fill_boundary_ns
    assert router._is_legacy_fill_duplicate(_at(0)) is False
    assert router._is_legacy_fill_duplicate(_at(1)) is True
    assert router._is_legacy_fill_duplicate(_at(boundary - 1)) is True
    assert router._is_legacy_fill_duplicate(_at(boundary)) is False

    deadline = router._legacy_fill_deadline_seconds
    monkeypatch.setattr(router_module, "time", SimpleNamespace(monotonic=lambda: deadline))
    assert router._is_legacy_fill_duplicate(_at(1)) is False


def test_a_loaded_window_over_its_size_keeps_the_newest_keys(tmp_path, monkeypatch) -> None:
    class Bounded(collections.OrderedDict):
        reads = 0

        def __len__(self) -> int:
            self.reads += 1
            if self.reads > 50:
                raise RuntimeError("the window never shrank")
            return super().__len__()

    router = _router(tmp_path / "window", monkeypatch, "v4|1", "v4|2", "v4|3")
    router._fill_dedup_max_size = 2
    router._seen_fill_ids = Bounded()
    router._load_fill_dedup()
    assert list(router._seen_fill_ids) == ["v4|2", "v4|3"]


def test_the_window_is_on_disk_before_it_replaces_the_old_one(tmp_path, monkeypatch) -> None:
    path = tmp_path / "missing" / "deeper" / "window"
    router = _router(path, monkeypatch)
    router._seen_fill_ids["v4|1"] = None
    synced: list[tuple[int, bool]] = []
    real_fsync = os.fsync

    writer = threading.current_thread()

    def fsync(descriptor: int) -> None:
        if threading.current_thread() is writer:
            synced.append((os.fstat(descriptor).st_size, path.exists()))
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    router.persist_fill_dedup()
    assert json.loads(path.read_text(encoding="utf-8")) == "v4|1"
    assert synced == [(path.stat().st_size, False)]


def test_a_bare_file_name_is_written_in_the_working_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    router = _router("window", monkeypatch)
    router._seen_fill_ids["v4|1"] = None
    router.persist_fill_dedup()
    assert json.loads((tmp_path / "window").read_text(encoding="utf-8")) == "v4|1"


def _recover(router: ExecutionRouter, method: str, dlq: OrphanedFillDLQ) -> None:
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
    ):
        result = getattr(router, method)(*([""] if method == "recover_fill_gaps" else []))
        if asyncio.iscoroutine(result):
            asyncio.run(result)


@pytest.mark.parametrize("method", ["recover_fill_gaps", "_retry_orphaned_fills"])
def test_a_known_fill_leaves_the_queue_and_an_interrupted_one_stays(tmp_path, monkeypatch, method) -> None:
    router = _router(tmp_path / "window", monkeypatch)
    known, waiting = _fill("known"), _fill("waiting")
    for fill in (known, waiting):
        router._seen_fill_ids[fill_dedup_key(fill)] = None
    dlq = OrphanedFillDLQ(max_size=10, persist_path=str(tmp_path / "fills"))
    dlq.add(known)
    _recover(router, method, dlq)
    assert dlq.count == 0

    def trace(_stage: str, fill) -> None:
        if fill.fill_id == "waiting":
            raise asyncio.CancelledError

    monkeypatch.setattr(router, "_trace_fill", trace)
    dlq.add(known)
    dlq.add(waiting)
    with pytest.raises(asyncio.CancelledError):
        _recover(router, method, dlq)
    assert dlq.count == 1
