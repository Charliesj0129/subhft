"""Compiled LOB (hotpath.lob.lob_apply_one) vs feed_adapter.lob_engine.LOBEngine.

Same BidAsk/Tick sequence into both. After every event the kernel must agree
with the reference on: whether stats are emitted, every LOBStatsEvent field
(ts, imbalance, best bid/ask, depths, mid_price_x2, spread_scaled), and the book
itself (levels, last trade, version). Sequences include 0-5 levels per side,
zero / late / repeated timestamps, crossed, locked, one-sided and empty books
and zero-priced levels. Prices are scaled ints (x10000).
"""

from __future__ import annotations

import collections
from typing import Any

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hft_platform.events import BidAskEvent, MetaData, TickEvent
from hft_platform.feed_adapter import lob_engine as lob_engine_mod
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.lob import STATS_EMIT, STATS_NONE, lob_apply_one, new_books

SYMBOLS = ["TMFL6", "TXFL6", "MXFL6"]
PX = 10_000
TS_BASE = 1_800_000_000_000_000_000
COVERAGE: collections.Counter[str] = collections.Counter()


@pytest.fixture(autouse=True)
def _reference_without_local_ts_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reference reads HFT_LOB_LOCAL_TS once at import; the kernel refuses that mode, so compare without it."""
    monkeypatch.setattr(lob_engine_mod, "_LOCAL_TS_ENABLED", False)


def _bidask_row(sym: int, ts: int, bids: list[tuple[int, int]], asks: list[tuple[int, int]]) -> np.ndarray:
    ev = np.zeros(L.EVENT_WIDTH, np.int64)
    ev[L.EV_KIND] = L.KIND_BIDASK
    ev[L.EV_SYM] = sym
    ev[L.EV_EXCH_TS] = ts
    ev[L.EV_N_BID] = len(bids)
    ev[L.EV_N_ASK] = len(asks)
    for k, (p, q) in enumerate(bids):
        ev[L.EV_BID_PX + k] = p
        ev[L.EV_BID_QTY + k] = q
    for k, (p, q) in enumerate(asks):
        ev[L.EV_ASK_PX + k] = p
        ev[L.EV_ASK_QTY + k] = q
    return ev


def _tick_row(sym: int, ts: int, price: int, qty: int) -> np.ndarray:
    ev = np.zeros(L.EVENT_WIDTH, np.int64)
    ev[L.EV_KIND] = L.KIND_TICK
    ev[L.EV_SYM] = sym
    ev[L.EV_EXCH_TS] = ts
    ev[L.EV_LAST_PX] = price
    ev[L.EV_LAST_QTY] = qty
    return ev


def _py_bidask(seq: int, sym: int, ts: int, bids: list[tuple[int, int]], asks: list[tuple[int, int]]) -> BidAskEvent:
    return BidAskEvent(
        meta=MetaData(seq=seq, topic="bidask", source_ts=ts, local_ts=0),
        symbol=SYMBOLS[sym],
        bids=np.array(bids, np.int64).reshape(-1, 2),
        asks=np.array(asks, np.int64).reshape(-1, 2),
    )


def _py_tick(seq: int, sym: int, ts: int, price: int, qty: int) -> TickEvent:
    return TickEvent(
        meta=MetaData(seq=seq, topic="tick", source_ts=ts, local_ts=0),
        symbol=SYMBOLS[sym],
        price=price,
        volume=qty,
        total_volume=0,
        bid_side_total_vol=0,
        ask_side_total_vol=0,
        is_simtrade=False,
        is_odd_lot=False,
    )


class _Pair:
    """Reference LOBEngine and kernel books driven by the same events."""

    def __init__(self) -> None:
        self.ref = LOBEngine()
        self.books, self.imb = new_books(len(SYMBOLS))
        self.seq = 0

    def bidask(self, sym: int, ts: int, bids: list[tuple[int, int]], asks: list[tuple[int, int]]) -> tuple[Any, int]:
        self.seq += 1
        stats = self.ref.process_event(_py_bidask(self.seq, sym, ts, bids, asks))
        return stats, int(lob_apply_one(self.books, self.imb, _bidask_row(sym, ts, bids, asks)))

    def tick(self, sym: int, ts: int, price: int, qty: int) -> tuple[Any, int]:
        self.seq += 1
        stats = self.ref.process_event(_py_tick(self.seq, sym, ts, price, qty))
        return stats, int(lob_apply_one(self.books, self.imb, _tick_row(sym, ts, price, qty)))

    def stats_diff(self, sym: int, stats: Any) -> dict[str, tuple[Any, Any]]:
        """Every LOBStatsEvent field, as {field: (reference, kernel)} for the fields that differ."""
        b = self.books[sym]
        kernel = {
            "ts": int(b[L.BOOK_EXCH_TS]),
            "imbalance": float(self.imb[sym]),
            "best_bid": int(b[L.BOOK_BEST_BID]),
            "best_ask": int(b[L.BOOK_BEST_ASK]),
            "bid_depth": int(b[L.BOOK_BID_DEPTH]),
            "ask_depth": int(b[L.BOOK_ASK_DEPTH]),
            "mid_price_x2": int(b[L.BOOK_MID_X2]),
            "spread_scaled": int(b[L.BOOK_SPREAD]),
        }
        diff = {k: (getattr(stats, k), v) for k, v in kernel.items() if getattr(stats, k) != v}
        if stats.symbol != SYMBOLS[sym]:
            diff["symbol"] = (stats.symbol, SYMBOLS[sym])
        return diff

    def book_diff(self, sym: int) -> dict[str, tuple[Any, Any]]:
        """Book contents and trade/version state against the reference BookState."""
        ref = self.ref.books.get(SYMBOLS[sym])
        b = self.books[sym]
        if ref is None:
            return {} if int(b[L.BOOK_VERSION]) == 0 and int(b[L.BOOK_EXCH_TS]) == 0 else {"book": (None, b.tolist())}
        diff: dict[str, tuple[Any, Any]] = {}
        nb, na = int(b[L.BOOK_N_BID]), int(b[L.BOOK_N_ASK])
        k_bids = [(int(b[L.BOOK_BID_PX + k]), int(b[L.BOOK_BID_QTY + k])) for k in range(nb)]
        k_asks = [(int(b[L.BOOK_ASK_PX + k]), int(b[L.BOOK_ASK_QTY + k])) for k in range(na)]
        r_bids = [(int(p), int(q)) for p, q in np.asarray(ref.bids).reshape(-1, 2)]
        r_asks = [(int(p), int(q)) for p, q in np.asarray(ref.asks).reshape(-1, 2)]
        for name, got, want in (
            ("bids", k_bids, r_bids),
            ("asks", k_asks, r_asks),
            ("last_price", int(b[L.BOOK_LAST_PX]), ref.last_price),
            ("last_volume", int(b[L.BOOK_LAST_QTY]), ref.last_volume),
            ("version", int(b[L.BOOK_VERSION]), ref.version),
            ("exch_ts", int(b[L.BOOK_EXCH_TS]), ref.exch_ts),
        ):
            if got != want:
                diff[name] = (want, got)
        return diff


# ---- property: arbitrary sequences ------------------------------------------------------

_level_px = st.one_of(st.just(0), st.integers(22_990, 23_010).map(lambda p: p * PX))
_level_qty = st.integers(0, 1_000_000)
_levels = st.lists(st.tuples(_level_px, _level_qty), min_size=0, max_size=5)
_ts = st.one_of(st.just(0), st.integers(0, 12).map(lambda k: TS_BASE + k * 1_000_000))
_event = st.one_of(
    st.tuples(st.just("bidask"), st.integers(0, 2), _ts, _levels, _levels),
    st.tuples(
        st.just("tick"), st.integers(0, 2), _ts, st.integers(1, 40_000).map(lambda p: p * PX), st.integers(0, 50)
    ),
)


def _record(stats: Any, ts: int, prev_ts: int, bids: list, asks: list) -> None:
    """Count which book shapes the generator really produced, so a green run cannot be vacuous."""
    if stats.best_bid == 0 and stats.best_ask == 0:
        COVERAGE["empty"] += 1
    elif stats.best_bid == 0 or stats.best_ask == 0:
        COVERAGE["one_sided"] += 1
    elif stats.mid_price_x2 == 0:
        COVERAGE["crossed"] += 1
    elif stats.spread_scaled == 0:
        COVERAGE["locked"] += 1
    else:
        COVERAGE["valid"] += 1
    if ts == 0:
        COVERAGE["zero_ts"] += 1
    elif 0 < ts < prev_ts:
        COVERAGE["late"] += 1
    if any(p > 0 and q == 0 for p, q in bids[:1] + asks[:1]):
        COVERAGE["zero_top_qty"] += 1
    if any(p == 0 for p, _ in bids[:1] + asks[:1]):
        COVERAGE["zero_top_price"] += 1


@settings(max_examples=250, deadline=None, derandomize=True, database=None, suppress_health_check=list(HealthCheck))
@given(events=st.lists(_event, min_size=1, max_size=40))
def _lob_sequences_match_reference(events: list[tuple]) -> None:
    pair = _Pair()
    for i, ev in enumerate(events):
        if ev[0] == "bidask":
            _, sym, ts, bids, asks = ev
            prev_ts = int(pair.books[sym][L.BOOK_EXCH_TS])
            stats, code = pair.bidask(sym, ts, bids, asks)
            assert (stats is not None) == (code == STATS_EMIT), (i, ev, stats, code)
            if stats is not None:
                assert pair.stats_diff(sym, stats) == {}, (i, ev)
                _record(stats, ts, prev_ts, bids, asks)
        else:
            _, sym, ts, price, qty = ev
            stats, code = pair.tick(sym, ts, price, qty)
            assert stats is None and code == STATS_NONE, (i, ev, stats, code)
            COVERAGE["tick"] += 1
        for s in range(len(SYMBOLS)):
            assert pair.book_diff(s) == {}, (i, ev, s)


def test_lob_kernel_matches_reference_on_arbitrary_bidask_tick_sequences() -> None:
    COVERAGE.clear()
    _lob_sequences_match_reference()
    for shape in ("valid", "crossed", "locked", "empty", "one_sided", "late", "zero_ts", "tick", "zero_top_qty"):
        assert COVERAGE[shape] > 0, (shape, dict(COVERAGE))


# ---- explicit shapes with known answers ---------------------------------------------------


def test_lob_two_sided_book_reports_scaled_mid_spread_and_top_imbalance() -> None:
    pair = _Pair()
    stats, code = pair.bidask(0, TS_BASE, [(23_000 * PX, 3), (22_999 * PX, 7)], [(23_001 * PX, 1), (23_002 * PX, 4)])
    assert code == STATS_EMIT and stats is not None
    assert pair.stats_diff(0, stats) == {}
    b = pair.books[0]
    assert int(b[L.BOOK_MID_X2]) == 23_000 * PX + 23_001 * PX
    assert int(b[L.BOOK_SPREAD]) == 1 * PX
    assert int(b[L.BOOK_BID_DEPTH]) == 10 and int(b[L.BOOK_ASK_DEPTH]) == 5
    assert float(pair.imb[0]) == (3 - 1) / (3 + 1)


def test_lob_crossed_book_reads_invalid_and_still_emits_stats() -> None:
    pair = _Pair()
    stats, code = pair.bidask(0, TS_BASE, [(23_005 * PX, 2)], [(23_000 * PX, 2)])
    assert code == STATS_EMIT and stats is not None
    assert pair.stats_diff(0, stats) == {}
    b = pair.books[0]
    assert (int(b[L.BOOK_MID_X2]), int(b[L.BOOK_SPREAD]), float(pair.imb[0])) == (0, 0, 0.0)
    assert int(b[L.BOOK_BEST_BID]) == 23_005 * PX and int(b[L.BOOK_BEST_ASK]) == 23_000 * PX


def test_lob_locked_book_has_zero_spread_but_valid_mid() -> None:
    pair = _Pair()
    stats, code = pair.bidask(0, TS_BASE, [(23_000 * PX, 5)], [(23_000 * PX, 5)])
    assert code == STATS_EMIT and stats is not None
    assert pair.stats_diff(0, stats) == {}
    assert int(pair.books[0][L.BOOK_MID_X2]) == 2 * 23_000 * PX
    assert int(pair.books[0][L.BOOK_SPREAD]) == 0


def test_lob_one_sided_and_empty_books_have_zero_mid_and_zero_imbalance() -> None:
    pair = _Pair()
    for bids, asks in (
        ([(23_000 * PX, 4)], []),
        ([], [(23_001 * PX, 4)]),
        ([], []),
        ([(0, 9)], [(23_001 * PX, 9)]),
    ):
        stats, code = pair.bidask(0, TS_BASE, bids, asks)
        assert code == STATS_EMIT and stats is not None
        assert pair.stats_diff(0, stats) == {}
        assert (int(pair.books[0][L.BOOK_MID_X2]), float(pair.imb[0])) == (0, 0.0)


def test_lob_zero_top_quantities_give_zero_imbalance_not_a_division_error() -> None:
    pair = _Pair()
    stats, code = pair.bidask(0, TS_BASE, [(23_000 * PX, 0)], [(23_001 * PX, 0)])
    assert code == STATS_EMIT and stats is not None
    assert pair.stats_diff(0, stats) == {}
    assert float(pair.imb[0]) == 0.0
    assert int(pair.books[0][L.BOOK_MID_X2]) == 23_000 * PX + 23_001 * PX


def test_lob_late_packet_is_kept_out_of_the_book_but_stats_are_still_emitted() -> None:
    pair = _Pair()
    pair.bidask(0, TS_BASE + 5_000_000, [(23_000 * PX, 3)], [(23_001 * PX, 3)])
    version = int(pair.books[0][L.BOOK_VERSION])
    stats, code = pair.bidask(0, TS_BASE + 1_000_000, [(10_000 * PX, 9)], [(10_001 * PX, 9)])
    assert code == STATS_EMIT and stats is not None
    assert pair.stats_diff(0, stats) == {}
    assert stats.best_bid == 23_000 * PX
    assert int(pair.books[0][L.BOOK_VERSION]) == version
    assert int(pair.books[0][L.BOOK_EXCH_TS]) == TS_BASE + 5_000_000


def test_lob_zero_timestamp_update_keeps_the_previous_exchange_time() -> None:
    pair = _Pair()
    pair.bidask(0, TS_BASE, [(23_000 * PX, 3)], [(23_001 * PX, 3)])
    stats, code = pair.bidask(0, 0, [(23_002 * PX, 1)], [(23_003 * PX, 1)])
    assert code == STATS_EMIT and stats is not None
    assert stats.ts == TS_BASE
    assert pair.stats_diff(0, stats) == {}
    assert pair.book_diff(0) == {}


def test_lob_tick_updates_last_trade_without_emitting_stats_and_respects_late_ticks() -> None:
    pair = _Pair()
    stats, code = pair.tick(0, TS_BASE + 2_000_000, 23_000 * PX, 3)
    assert stats is None and code == STATS_NONE
    stats, code = pair.tick(0, TS_BASE + 1_000_000, 22_000 * PX, 9)
    assert stats is None and code == STATS_NONE
    b = pair.books[0]
    assert (int(b[L.BOOK_LAST_PX]), int(b[L.BOOK_LAST_QTY])) == (23_000 * PX, 3)
    assert pair.book_diff(0) == {}


def test_lob_symbols_do_not_share_book_state() -> None:
    pair = _Pair()
    pair.bidask(0, TS_BASE, [(23_000 * PX, 3)], [(23_001 * PX, 3)])
    pair.bidask(1, TS_BASE, [(41_000 * PX, 1)], [(41_002 * PX, 2)])
    assert int(pair.books[0][L.BOOK_BEST_BID]) == 23_000 * PX
    assert int(pair.books[1][L.BOOK_BEST_BID]) == 41_000 * PX
    assert int(pair.books[2][L.BOOK_VERSION]) == 0
