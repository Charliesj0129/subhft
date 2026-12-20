"""R47 lockstep alignment on the tap sequence carried from the quote callback.

The kernel keys each R47 decision by EV_SOURCE_SEQ of the row that produced it. QuotePacker writes its
tap sequence into that column, and the legacy path hands the same sequence to the normalized event, so
the Python expectation keys match the kernel's keys.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from hft_platform.events import LOBStatsEvent
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feed_adapter import normalizer as normalizer_mod
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer
from hft_platform.feed_adapter.shioaji.tick_dispatcher import TickDispatcher
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.lockstep import LockstepComparator
from hft_platform.hotpath.ring import SpscRing
from hft_platform.services.market_data import MarketDataService
from tests.unit.hotpath.test_quote_ingress_wiring import _inline

SYMBOL = "TMFL6"


def _packer(capacity: int = 8) -> tuple[SpscRing, QuotePacker]:
    ring = SpscRing(capacity, L.EVENT_WIDTH)
    return ring, QuotePacker(ring, {SYMBOL: 0}, [10_000])


def _bidask(code: str = SYMBOL) -> dict:
    return {"code": code, "ts": 0, "bid_price": [100.15], "bid_volume": [2], "ask_price": [100.25], "ask_volume": [3]}


def _lob(tap_seq: int, normalizer_seq: int = 5) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=SYMBOL,
        ts=1000,
        imbalance=0.0,
        best_bid=1_001_500,
        best_ask=1_002_500,
        bid_depth=1,
        ask_depth=1,
        normalizer_seq=normalizer_seq,
        tap_seq=tap_seq,
    )


class _Spy:
    def __init__(self) -> None:
        self.expected_calls: list[tuple] = []

    def expected(self, sequence: int, symbol: int, decisions: tuple) -> None:
        self.expected_calls.append((sequence, symbol, decisions))


def test_tap_sequence_starts_at_one_and_is_written_into_each_committed_row() -> None:
    ring, packer = _packer()
    seqs = [
        packer.push_tick(SYMBOL, None, 100.0, 1),
        packer.push_bidask(SYMBOL, None, [100.0], [1], [100.5], [2]),
        packer.push_tick(SYMBOL, None, 101.0, 3),
    ]
    assert seqs == [1, 2, 3]
    assert [int(v) for v in ring.slots[:3, L.EV_SOURCE_SEQ]] == [1, 2, 3]


def test_refused_push_returns_zero_and_consumes_no_sequence_number() -> None:
    ring, packer = _packer()
    assert packer.push_tick("NOPE", None, 100.0, 1) == 0
    assert packer.push_tick(SYMBOL, None, -1.0, 1) == 0
    assert packer.push_tick(SYMBOL, None, 100.0, 1) == 1
    assert int(ring.slots[0, L.EV_SOURCE_SEQ]) == 1


def test_full_ring_refusal_returns_zero_and_the_sequence_stays_contiguous() -> None:
    _, packer = _packer(capacity=2)
    assert [packer.push_tick(SYMBOL, None, 100.0, 1) for _ in range(2)] == [1, 2]
    assert packer.push_tick(SYMBOL, None, 100.0, 1) == 0
    assert packer.counters.ring_full == 1


@pytest.mark.parametrize("use_deque", [False, True])
def test_worker_handler_sees_the_tap_sequence_of_its_own_callback(use_deque: bool) -> None:
    seen: list[tuple[str, int]] = []
    done = threading.Event()

    def handler(name: str) -> None:
        seen.append((name, normalizer_mod.pending_tap_seq()))
        if len(seen) == 2:
            done.set()

    taps = iter([11, 22])
    dispatcher = TickDispatcher(handler, None, use_deque=use_deque)
    dispatcher.set_hotpath_ingress(lambda args, kwargs, cb_tsc: next(taps))
    try:
        dispatcher.enqueue_tick("a")
        dispatcher.enqueue_tick("b")
        assert done.wait(5.0)
    finally:
        dispatcher.stop_worker()
    assert seen == [("a", 11), ("b", 22)]


@pytest.mark.parametrize("use_deque", [False, True])
def test_pending_tap_sequence_is_cleared_after_a_handler_that_raises(use_deque: bool) -> None:
    seen: list[tuple[str, int]] = []
    done = threading.Event()

    def handler(name: str) -> None:
        seen.append((name, normalizer_mod.pending_tap_seq()))
        if len(seen) == 2:
            done.set()
        if name == "a":
            raise ValueError("synthetic handler failure")

    taps = iter([11, 0])
    dispatcher = TickDispatcher(handler, None, use_deque=use_deque)
    dispatcher.set_hotpath_ingress(lambda args, kwargs, cb_tsc: next(taps))
    try:
        dispatcher.enqueue_tick("a")
        dispatcher.enqueue_tick("b")
        assert done.wait(5.0)
    finally:
        dispatcher.stop_worker()
    assert seen == [("a", 11), ("b", 0)]


def test_synchronous_dispatch_sets_and_clears_the_tap_sequence_when_the_handler_raises() -> None:
    seen: list[int] = []

    def handler(name: str) -> None:
        seen.append(normalizer_mod.pending_tap_seq())
        raise ValueError("synthetic handler failure")

    dispatcher = TickDispatcher(handler, None, quote_dispatch_async=False)
    dispatcher.set_hotpath_ingress(lambda args, kwargs, cb_tsc: 33)
    with pytest.raises(ValueError, match="synthetic handler failure"):
        dispatcher.enqueue_tick("a")
    assert seen == [33]
    assert normalizer_mod.pending_tap_seq() == 0


def test_normalizer_stamps_the_pending_tap_sequence_and_keeps_its_own_seq() -> None:
    norm = MarketDataNormalizer()
    normalizer_mod.set_pending_tap_seq(9)
    try:
        tapped = norm.normalize_bidask(_bidask())
    finally:
        normalizer_mod.clear_pending_tap_seq()
    plain = norm.normalize_bidask(_bidask())
    assert (tapped.meta.tap_seq, plain.meta.tap_seq) == (9, 0)
    assert (tapped.meta.seq, plain.meta.seq) == (1, 2)


def test_normalizer_stamps_the_pending_tap_sequence_on_ticks() -> None:
    norm = MarketDataNormalizer()
    normalizer_mod.set_pending_tap_seq(4)
    try:
        tapped = norm.normalize_tick({"code": SYMBOL, "close": 100.15, "volume": 2, "ts": 0})
    finally:
        normalizer_mod.clear_pending_tap_seq()
    plain = norm.normalize_tick({"code": SYMBOL, "close": 100.15, "volume": 2, "ts": 0})
    assert (tapped.meta.tap_seq, plain.meta.tap_seq) == (4, 0)


def test_lob_engine_and_feature_engine_carry_the_tap_sequence() -> None:
    norm = MarketDataNormalizer()
    normalizer_mod.set_pending_tap_seq(9)
    try:
        event = norm.normalize_bidask(_bidask())
    finally:
        normalizer_mod.clear_pending_tap_seq()
    stats = LOBEngine().process_event(event)
    assert isinstance(stats, LOBStatsEvent)
    assert stats.tap_seq == 9
    engine = FeatureEngine()
    engine.process_lob_stats(stats, local_ts_ns=1000)
    assert engine._states[SYMBOL].tap_seq == 9


def test_md_raw_queue_item_carries_the_tap_sequence_only_when_one_was_taken() -> None:
    svc = SimpleNamespace(raw_queue=asyncio.Queue(), _raw_consecutive_drops=0, metrics_registry=None)
    MarketDataService._enqueue_raw(svc, "TSE", {"code": "2330"}, 7)
    MarketDataService._enqueue_raw(svc, "TSE", {"code": "2330"})
    assert svc.raw_queue.get_nowait() == ("TSE", {"code": "2330"}, 7)
    assert svc.raw_queue.get_nowait() == ("TSE", {"code": "2330"})


def test_ingest_callback_returns_the_tap_sequence_of_the_row_it_committed(tmp_path) -> None:
    assembly, _, engine = _inline(tmp_path)
    payload = SimpleNamespace(code=SYMBOL, ts=0, bid_price=[100.15], bid_volume=[2], ask_price=[100.25], ask_volume=[3])
    assert assembly.ingest_callback((payload,), {}, 0) == 1
    assert assembly.ingest_callback((payload,), {}, 0) == 2
    assert assembly.ingest_callback((SimpleNamespace(code="NOPE", close=1.0, volume=1),), {}, 0) == 0
    assert [int(v) for v in engine.events.slots[:2, L.EV_SOURCE_SEQ]] == [1, 2]


def test_after_strategy_keys_the_expectation_by_the_tap_sequence(tmp_path) -> None:
    spy = _Spy()
    assembly, _, engine = _inline(tmp_path)
    assembly.stack.comparator = spy
    assembly.after_strategy(assembly.strategy, _lob(tap_seq=7, normalizer_seq=5), (), ())
    assert spy.expected_calls == [(7, engine.symbol_ids[SYMBOL], ())]


def test_after_strategy_posts_nothing_for_an_untapped_quote_and_counts_it(tmp_path) -> None:
    spy = _Spy()
    assembly, _, _ = _inline(tmp_path)
    assembly.stack.comparator = spy
    assembly.after_strategy(assembly.strategy, _lob(tap_seq=0), (), ())
    assert spy.expected_calls == []
    assert assembly.lockstep_untapped == 1


def test_real_comparator_pairs_the_kernel_row_with_the_tapped_expectation(tmp_path) -> None:
    mismatches: list[str] = []
    comparator = LockstepComparator(mismatches.append, 1)
    assembly, _, engine = _inline(tmp_path)
    assembly.stack.comparator = comparator
    symbol = engine.symbol_ids[SYMBOL]
    assembly.after_strategy(assembly.strategy, _lob(tap_seq=7), (), ())
    comparator.consume([[7, symbol, 0, 0, 0, 0]])
    assert mismatches == []
    assert comparator.matches == 1


def test_real_comparator_flags_a_wrong_tap_sequence_as_a_missing_decision(tmp_path) -> None:
    mismatches: list[str] = []
    comparator = LockstepComparator(mismatches.append, 1)
    assembly, _, engine = _inline(tmp_path)
    assembly.stack.comparator = comparator
    symbol = engine.symbol_ids[SYMBOL]
    assembly.after_strategy(assembly.strategy, _lob(tap_seq=8), (), ())
    comparator.consume([[7, symbol, 0, 0, 0, 0]])
    assert mismatches == []
    aged = 2_000_000_000
    for store in (comparator._python, comparator._kernel):
        for key, (payload, stamp) in list(store.items()):
            store[key] = (payload, stamp - aged)
    comparator.consume([])
    assert mismatches == ["missing_decision"]


def test_enforce_untapped_new_intent_releases_the_strategy_pending(tmp_path) -> None:
    """An untapped quote never reached the kernel, so a NEW the strategy asked for must be released, not held."""
    from hft_platform.contracts.strategy import IntentType, OrderIntent, Side
    from hft_platform.hotpath.assembly import MODE_ENFORCE

    spy = _Spy()
    assembly, _, _ = _inline(tmp_path)
    assembly.stack.comparator = spy
    assembly.mode = MODE_ENFORCE
    released: list[tuple] = []
    assembly._apply_kernel_release = lambda symbol, side, already: released.append((symbol, side, already))
    intent = OrderIntent(1, assembly.strategy_id, SYMBOL, IntentType.NEW, Side.BUY, 1_001_500, 1)
    assert assembly.after_strategy(assembly.strategy, _lob(tap_seq=0), (intent,), ()) is True
    assert spy.expected_calls == []
    assert released == [(SYMBOL, int(Side.BUY), False)]
