"""The batched loader and event builder give what the line-by-line versions they replaced gave."""

from __future__ import annotations

import gc
import io
import json
import random
import tarfile
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from hft_platform.core import timebase
from hft_platform.replay import wal_fixture_loader
from hft_platform.replay.strategy_replay import _deterministic_clock, _market_data_row_to_event
from hft_platform.replay.wal_fixture_loader import load_market_data_events

HEADER = json.dumps({"__wal_table__": "hft.market_data"})


def _write(path: Path, shards: list[list[str]]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for i, lines in enumerate(shards):
            data = "\n".join(lines).encode()
            info = tarfile.TarInfo(f"s{i}.jsonl")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _reference(shards: list[list[str]], symbols: set[str] | None) -> list[dict[str, Any]]:
    """The line-by-line parse the loader used before."""
    rows = []
    for lines in shards:
        body = [line.strip() for line in lines if line.strip()]
        if not body or json.loads(body[0]).get("__wal_table__") != "hft.market_data":
            continue
        for line in body[1:]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if symbols is None or row.get("symbol") in symbols:
                rows.append(row)
    return sorted(rows, key=lambda r: int(r.get("exch_ts", 0)))


def _row(rng: random.Random, i: int) -> dict[str, Any]:
    depth = rng.randrange(6)
    other = rng.choice([depth, depth, 0, max(0, depth - 1)])
    return {
        "symbol": rng.choice(["TMFJ6", "TXFJ6"]),
        "type": rng.choice(["BidAsk", "Tick", "Snapshot", ""]),
        "exch_ts": rng.randrange(400),
        "ingest_ts": i,
        "seq_no": i,
        "price_scaled": rng.randrange(10**9),
        "volume": rng.randrange(9),
        "bids_price": [rng.randrange(10**9) for _ in range(depth)],
        "bids_vol": [rng.randrange(99) for _ in range(depth)],
        "asks_price": [rng.randrange(10**9) + 0.75 for _ in range(other)],
        "asks_vol": [rng.randrange(99) for _ in range(depth)],
        "trade_direction": rng.choice([-1, 0, 1]),
    }


def _shards(damaged: bool) -> list[list[str]]:
    rng = random.Random(11)
    shards = [[HEADER, *(json.dumps(_row(rng, i)) for i in range(n))] for n in (0, 1, 700, 1500)]
    shards.append([json.dumps({"__wal_table__": "hft.fills"}), json.dumps(_row(rng, 0))])
    shards.append([])
    if damaged:
        shards[2][5] = shards[2][5][:40]
        shards[2][300:300] = ["", "   ", "not json", '{"symbol": "TMFJ6", "exch_ts": 1', '"seq_no": 2}']
        shards[3].append(shards[3][-1][:-9])
    return shards


@pytest.mark.parametrize("symbols", [None, {"TMFJ6"}])
@pytest.mark.parametrize("damaged", [False, True])
def test_batched_parse_yields_the_rows_and_order_of_the_line_by_line_parse(
    damaged: bool, symbols: set[str] | None, tmp_path: Path
) -> None:
    shards = _shards(damaged)
    path = _write(tmp_path / "f.tar.gz", shards)
    expected = _reference(shards, symbols)
    assert len(expected) > 900
    assert list(load_market_data_events(path, symbols=symbols)) == expected


@pytest.mark.parametrize("enabled", [True, False])
def test_loading_leaves_the_garbage_collector_as_it_was(enabled: bool, tmp_path: Path) -> None:
    path = _write(tmp_path / "f.tar.gz", _shards(False))
    was_enabled = gc.isenabled()
    try:
        (gc.enable if enabled else gc.disable)()
        next(iter(load_market_data_events(path)))
        assert gc.isenabled() is enabled
    finally:
        (gc.enable if was_enabled else gc.disable)()


def test_a_line_pair_that_only_parses_when_joined_is_dropped() -> None:
    lines = ['{"exch_ts": 1', '"seq_no": 2}', '{"exch_ts": 3}']
    assert wal_fixture_loader._parse_batch(lines) == [{"exch_ts": 3}]


def test_book_arrays_and_stats_match_an_element_by_element_build() -> None:
    rng = random.Random(3)
    books = 0
    for i in range(500):
        row = {**_row(rng, i), "type": "BidAsk"}
        event = _market_data_row_to_event(row)
        for side, prices, vols in (("bids", "bids_price", "bids_vol"), ("asks", "asks_price", "asks_vol")):
            got = getattr(event, side)
            n = min(len(row[prices]), len(row[vols]))
            assert got.dtype == np.int64 and got.shape == (n, 2) and got.flags.writeable
            assert got.tolist() == [[int(row[prices][k]), int(row[vols][k])] for k in range(n)]
        if not (len(event.bids) and len(event.asks)):
            assert event.stats is None
            continue
        books += 1
        bid, ask = int(event.bids[0, 0]), int(event.asks[0, 0])
        bid_depth, ask_depth = int(event.bids[:, 1].sum()), int(event.asks[:, 1].sum())
        total = bid_depth + ask_depth
        imbalance = (bid_depth - ask_depth) / total if total else 0.0
        assert event.stats == (bid, ask, bid_depth, ask_depth, (bid + ask) / 2.0, float(ask - bid), imbalance)
        assert [type(v) for v in event.stats] == [int, int, int, int, float, float, float]
    assert books > 100


def test_the_replay_clock_reads_the_current_event_time_and_is_restored() -> None:
    before = timebase.now_ns
    with _deterministic_clock() as clock:
        clock["now"] = 17
        assert timebase.now_ns() == 17
    assert timebase.now_ns is before
