"""Tap sequence through the sharded market-data workers (HFT_MD_WORKERS>=1).

The hot-path tap returns a sequence for each quote it packs into the kernel ring, and the R47 lockstep pairs
each kernel decision with the Python decision made on the LOBStatsEvent that carries the same sequence. These
tests check that the sharded path hands that sequence to the worker's normalizer, so the committed tick,
bidask and LOBStatsEvent carry it, per-symbol order is kept, and untapped quotes carry 0.

Safe under free-threaded 3.14t: no extension beyond numpy, threads only, no event-loop plugin.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import sys
import threading
from collections import deque
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.events import LOBStatsEvent
from hft_platform.feed_adapter import normalizer as normalizer_mod
from hft_platform.services._md_sharded import R_EVENT, R_STATS, ShardedMDPipeline, ShardWorker

TAPPED = ("TMFL6", "TMFA7")


def _bidask(code: str, n: int) -> dict:
    px = 100.0 + (n % 20) * 0.05
    return {
        "code": code,
        "ts": 0,
        "bid_price": [round(px, 2)],
        "bid_volume": [1 + n % 3],
        "ask_price": [round(px + 0.05, 2)],
        "ask_volume": [2],
    }


async def _wait_until(pred, timeout_s: float = 90.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not pred():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.001)


def _pending_compute(raw: dict, w: ShardWorker) -> tuple:
    return (raw["code"], (raw["n"], normalizer_mod.pending_tap_seq()), None, None, None, None, None, w.epoch)


def test_worker_compute_sees_the_tap_sequence_offered_with_its_quote_and_zero_otherwise() -> None:
    async def main() -> list[tuple[int, int]]:
        seen: list[tuple[int, int]] = []
        pipe = ShardedMDPipeline(1, 64, 256, _pending_compute, lambda r: seen.append(r[R_EVENT]))
        pipe.start(asyncio.get_running_loop())
        pipe.offer({"code": "A", "n": 0}, 7)
        pipe.offer({"code": "A", "n": 1})
        pipe.offer({"code": "A", "n": 2}, 8)
        pipe.offer({"code": "A", "n": 3}, 0)
        await _wait_until(lambda: len(seen) == 4)
        pipe.stop()
        return seen

    assert asyncio.run(main()) == [(0, 7), (1, 0), (2, 8), (3, 0)]


def test_pending_tap_sequence_is_cleared_when_compute_rejects_the_tapped_quote() -> None:
    def compute(raw: dict, w: ShardWorker) -> tuple | None:
        if raw["n"] == 0:
            return None
        return _pending_compute(raw, w)

    async def main() -> tuple[list[tuple[int, int]], int]:
        seen: list[tuple[int, int]] = []
        pipe = ShardedMDPipeline(1, 64, 256, compute, lambda r: seen.append(r[R_EVENT]))
        pipe.start(asyncio.get_running_loop())
        pipe.offer({"code": "A", "n": 0}, 5)
        pipe.offer({"code": "A", "n": 1})
        await _wait_until(lambda: len(seen) == 1)
        pipe.stop()
        return seen, pipe.stats()["rejected"]

    assert asyncio.run(main()) == ([(1, 0)], 1)


def test_dropped_tapped_quote_is_counted_separately_and_stats_count_tapped_items() -> None:
    pipe = ShardedMDPipeline(1, 2, 256, _pending_compute, lambda r: None)
    pipe._admitting = True  # admit without starting workers so the inbox fills
    assert pipe.offer({"code": "A", "n": 0}, 1) is True
    assert pipe.offer({"code": "A", "n": 1}) is True
    assert pipe.offer({"code": "A", "n": 2}, 2) is False
    assert pipe.offer({"code": "A", "n": 3}) is False
    stats = pipe.stats()
    assert (stats["queued"], stats["dropped"], stats["tapped_dropped"]) == (2, 2, 1)


def test_reconnect_drain_drops_tapped_inputs_like_untapped_ones() -> None:
    pipe = ShardedMDPipeline(2, 16, 256, _pending_compute, lambda r: None)
    pipe._admitting = True
    for n in range(4):
        pipe.offer({"code": "A", "n": n}, n + 1)
        pipe.offer({"code": "B", "n": n})
    assert pipe.drain_stale_inputs() == 8
    assert pipe.stats()["queued"] == 0


def _sharded_service(monkeypatch: pytest.MonkeyPatch, workers: int) -> object:
    from hft_platform.services.market_data import MarketDataService

    monkeypatch.setenv("HFT_MD_WORKERS", str(workers))
    return MarketDataService(MagicMock(), asyncio.Queue(maxsize=200_000), SimpleNamespace())


def _thread_safe_tap() -> tuple[object, dict[str, list[int]]]:
    """A stand-in for the hot-path ingress: one global sequence, only for TAPPED symbols, like QuotePacker."""
    lock = threading.Lock()
    counter = itertools.count(1)
    issued: dict[str, list[int]] = {s: [] for s in TAPPED}

    def ingress(args: tuple, kwargs: dict, cb_tsc: int) -> int:
        payload = args[-1]
        code = payload["code"]
        if code not in issued:
            return 0
        with lock:
            seq = next(counter)
            issued[code].append(seq)
        return seq

    return ingress, issued


@pytest.mark.timeout(120)
@pytest.mark.parametrize("workers", [1, 2, 4])
def test_committed_events_carry_the_tap_sequence_in_per_symbol_order(
    monkeypatch: pytest.MonkeyPatch, workers: int
) -> None:
    """Four broker threads (one per quote connection) feed real normalizer + LOB on N workers."""
    svc = _sharded_service(monkeypatch, workers)
    ingress, issued = _thread_safe_tap()
    svc._hotpath_ingress = ingress
    svc._hotpath_read_tsc = lambda: 0
    svc._hotpath_fault = None
    plain = [f"S{i:03d}" for i in range(14)]
    # Each connection owns its symbols, as the quote pool shards the universe; tapped ones sit on two of them.
    connections = [[TAPPED[0], *plain[0:3]], [TAPPED[1], *plain[3:7]], plain[7:10], plain[10:14]]
    per_symbol = 300
    total = per_symbol * sum(len(c) for c in connections)
    committed: list[tuple[str, int, int, int]] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        svc.loop = loop
        pipe = svc._md_shards
        inner_commit = pipe._commit

        def commit(result: tuple) -> None:
            event = result[R_EVENT]
            stats = result[R_STATS]
            stats_seq = stats.tap_seq if isinstance(stats, LOBStatsEvent) else -1
            committed.append((event.symbol, event.meta.tap_seq, stats_seq, event.meta.seq))
            inner_commit(result)

        pipe._commit = commit
        pipe.start(loop)

        def connection(symbols: list[str]) -> None:
            for n in range(per_symbol):
                for sym in symbols:
                    svc._on_shioaji_event("FUT", _bidask(sym, n))

        threads = [threading.Thread(target=connection, args=(c,)) for c in connections]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        await _wait_until(lambda: pipe.committed + pipe.stats()["rejected"] >= total)
        pipe.stop()

    asyncio.run(main())
    stats = svc._md_shards.stats()
    assert stats["dropped"] == 0 and stats["rejected"] == 0, stats
    assert len(committed) == total
    for sym in TAPPED:
        rows = [r for r in committed if r[0] == sym]
        event_seqs = [r[1] for r in rows]
        assert event_seqs == issued[sym], sym
        assert [r[2] for r in rows] == event_seqs, sym
        assert all(b > a for a, b in zip(event_seqs, event_seqs[1:])), sym
    assert all(r[1] == 0 and r[2] in (0, -1) for r in committed if r[0] not in TAPPED)
    normalizer_seqs = [r[3] for r in committed]
    assert len(set(normalizer_seqs)) == len(normalizer_seqs)


_RACE_INBOX_CAPACITY = 512
"""Bounds the race test's work per iteration: stats() copies and scans every inbox, so with room for 100,000
the unthrottled producer decided the runtime (nightly run 51462371023 timed out inside that scan)."""

_RACE_SWITCH_INTERVAL_S = 1e-5
"""At the 5 ms default every iteration can wait a whole GIL slice for the producer and each worker; short
slices also interleave the drain with the workers' pops far more often."""


@pytest.mark.timeout(120)
def test_reconnect_drain_and_stats_while_workers_pop_never_raise() -> None:
    """Under 3.14t a deque copied or iterated while its worker pops raises 'deque mutated during iteration'."""

    async def main() -> tuple[int, int, int]:
        committed = [0]
        pipe = ShardedMDPipeline(
            2, _RACE_INBOX_CAPACITY, 256, _pending_compute, lambda r: committed.__setitem__(0, committed[0] + 1)
        )
        pipe.start(asyncio.get_running_loop())
        stop = threading.Event()

        def produce() -> None:
            n = 0
            while not stop.is_set():
                pipe.offer({"code": f"S{n % 16}", "n": n}, n % 3)
                n += 1

        producer = threading.Thread(target=produce)
        producer.start()
        drained = 0
        try:
            for _ in range(2000):
                drained += pipe.drain_stale_inputs()
                pipe.stats()
                await asyncio.sleep(0)
        finally:
            stop.set()
            producer.join()
        # An item a worker is computing is in neither queue, so empty queues alone do not mean the end.
        with contextlib.suppress(AssertionError, TimeoutError):
            await _wait_until(lambda: pipe.stats()["offered"] == committed[0] + drained + pipe.stats()["dropped"])
        pipe.stop()
        stats = pipe.stats()
        return stats["offered"], committed[0] + drained + stats["dropped"], pipe.stale_drained - drained

    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(_RACE_SWITCH_INTERVAL_S)
    try:
        offered, accounted, stale_gap = asyncio.run(main())
    finally:
        sys.setswitchinterval(switch_interval)
    assert offered == accounted
    assert stale_gap == 0


class _PopOnlyDeque(deque):
    """A shard inbox whose iteration fails, as iterating one a worker pops concurrently may."""

    def __iter__(self):
        raise AssertionError("drain_stale_inputs iterated a shard inbox")


def test_drain_stale_inputs_pops_each_inbox_and_never_iterates_it() -> None:
    """The stress test above only reaches this race by luck: an iterating drain passed it 20 of 20 runs on 3.12."""
    pipe = ShardedMDPipeline(2, 8, 8, _pending_compute, lambda r: None)
    for worker in pipe._workers:
        worker.inbox = _PopOnlyDeque()
    pipe._admitting = True
    for n in range(6):
        pipe.offer({"code": f"S{n}", "n": n})

    assert pipe.drain_stale_inputs() == 6
    assert [len(w.inbox) for w in pipe._workers] == [0, 0]


def test_tap_sequence_set_by_a_dispatcher_worker_reaches_the_shard_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """TickDispatcher sets the sequence pending around the handler; the sharded offer must queue it."""
    svc = _sharded_service(monkeypatch, 2)
    svc.loop = MagicMock()
    pipe = svc._md_shards
    pipe._admitting = True
    normalizer_mod.set_pending_tap_seq(41)
    try:
        svc._on_shioaji_event("FUT", _bidask(TAPPED[0], 0))
    finally:
        normalizer_mod.clear_pending_tap_seq()
    svc._on_shioaji_event("FUT", _bidask(TAPPED[0], 1))
    inbox = pipe._workers[pipe.shard_of(TAPPED[0])].inbox
    items = list(inbox)
    assert [getattr(x, "tap_seq", 0) for x in items] == [41, 0]
    assert getattr(items[0], "raw", None) == _bidask(TAPPED[0], 0)
    assert items[1] == _bidask(TAPPED[0], 1)
