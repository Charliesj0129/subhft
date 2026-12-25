"""Refusal and boundary paths of the lockstep comparator, ordered ingress, window recorder, engine facade and boot seed."""

from __future__ import annotations

import importlib.util
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

import hft_platform.hotpath.ingest as ingest_mod
from hft_platform.events import BidAskEvent, MetaData, TickEvent
from hft_platform.hotpath import engine as engine_mod
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import ledger as Lg
from hft_platform.hotpath import lob as lob_mod
from hft_platform.hotpath import risk as R
from hft_platform.hotpath import window_recorder as W
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.feedback import OrderedIngress
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.journal import HotpathJournal
from hft_platform.hotpath.journal_boot import seed_from_broker_snapshot
from hft_platform.hotpath.lockstep import LockstepComparator
from hft_platform.hotpath.profile_guard import r47_pairable_ids
from hft_platform.hotpath.ring import HEAD, TAIL, SpscRing
from tests.unit.hotpath._interpreted import load_interpreted
from tests.unit.hotpath._r47_lockstep import ManualClock, clear_engine_env, install_clock
from tests.unit.hotpath.test_hotpath_engine_contracts import LIVE_SHAPE

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]


def comparator(capacity=8, rearm_n=2):
    reasons: list[str] = []
    return LockstepComparator(reasons.append, rearm_n, capacity), reasons


def kernel_row(seq, symbol, kind, side=0, price=100, qty=1):
    return [seq, symbol, kind, side, price, qty]


def test_a_kernel_table_that_fills_up_is_reported_as_overflow_and_forgets_everything():
    lock, reasons = comparator(capacity=2)
    lock.expected(9, 0, ((1, 0, 100, 1),))
    lock.consume([kernel_row(1, 0, 1), kernel_row(2, 0, 1), kernel_row(3, 0, 1)])
    assert reasons == ["kernel_decision_overflow"]
    assert lock.mismatches == 1
    assert lock.agreeing == 0
    assert not lock._python and not lock._kernel and not lock._complete


def test_a_ninth_decision_for_one_quote_and_a_decision_after_its_marker_are_invalid():
    lock, reasons = comparator()
    lock.consume([kernel_row(1, 0, 1)] * 9)
    assert reasons == ["kernel_decision_invalid"]
    assert not lock._kernel
    lock.consume([kernel_row(2, 0, 0), kernel_row(2, 0, 1)])
    assert reasons == ["kernel_decision_invalid", "kernel_decision_invalid"]
    assert lock.mismatches == 2


def test_a_second_marker_for_the_same_quote_is_a_duplicate_and_resets_the_agreement_count():
    lock, reasons = comparator(rearm_n=1)
    lock.expected(1, 0, ((1, 0, 100, 1),))
    lock.consume([kernel_row(1, 0, 1), kernel_row(1, 0, 0)])
    assert lock.matches == 1
    assert lock.agreeing == 1
    assert lock.ready
    lock.consume([kernel_row(2, 0, 0), kernel_row(2, 0, 0)])
    assert reasons == ["duplicate_kernel_decision_marker"]
    assert lock.agreeing == 0
    assert not lock.ready
    assert lock.matches == 1


def test_a_cancel_and_a_stale_cancel_at_one_price_are_one_decision():
    from hft_platform.hotpath import r47

    lock, reasons = comparator(rearm_n=1)
    lock.expected(1, 0, ((r47.IBK_CANCEL, 0, 100, 1),))
    lock.consume([kernel_row(1, 0, r47.IBK_CANCEL_STALE), kernel_row(1, 0, 0)])
    assert reasons == []
    assert lock.matches == 1
    lock.expected(2, 0, ((r47.IBK_CANCEL, 0, 100, 1),))
    lock.consume([kernel_row(2, 0, r47.IBK_CANCEL, price=101), kernel_row(2, 0, 0)])
    assert reasons == ["decision_mismatch:2:0"]


def tick_event(price=20000, symbol="TMFL6"):
    meta = MetaData(seq=1, source_ts=5, local_ts=6)
    return TickEvent(meta=meta, symbol=symbol, price=price, volume=3, trade_direction=1)


def book_event(levels=1, symbol="TMFL6"):
    meta = MetaData(seq=2, source_ts=7, local_ts=8)
    bids = [[20000 - i, 5] for i in range(levels)]
    asks = [[20010 + i, 6] for i in range(levels)]
    return BidAskEvent(meta=meta, symbol=symbol, bids=bids, asks=asks)


class FakeEngine:
    def __init__(self, capacity=4):
        self.symbol_ids = {"TMFL6": 0}
        self.events = SpscRing(capacity, L.EVENT_WIDTH)
        self.pushed: list[tuple[Any, ...]] = []

    def push_feedback(self, kind, symbol, **values):
        self.pushed.append((kind, symbol, values))
        return True


def test_feedback_is_refused_for_a_closed_ingress_and_an_unknown_symbol_and_otherwise_ordered_after_the_ring_head():
    engine = FakeEngine()
    ingress = OrderedIngress(engine)
    assert ingress.market(tick_event())
    assert ingress.feedback(3, "TMFL6", qty=2)
    assert ingress.feedback(3, "NOPE", qty=2) is False
    assert engine.pushed == [(3, 0, {"after_event": 1, "qty": 2})]
    ingress.close()
    assert ingress.feedback(3, "TMFL6", qty=2) is False
    assert len(engine.pushed) == 1


def test_market_refuses_what_the_kernel_cannot_hold_and_publishes_nothing_for_it():
    engine = FakeEngine()
    ingress = OrderedIngress(engine)
    assert ingress.market(tick_event(symbol="NOPE")) is False
    assert ingress.market(SimpleNamespace(symbol="TMFL6")) is False
    assert ingress.market(book_event(levels=L.MAX_LEVELS + 1)) is False
    assert engine.events.head() == 0
    assert ingress.market(book_event(levels=L.MAX_LEVELS))
    row = engine.events.slots[0]
    assert (int(row[L.EV_KIND]), int(row[L.EV_N_BID]), int(row[L.EV_N_ASK])) == (L.KIND_BIDASK, 5, 5)
    assert int(row[L.EV_BID_PX]) == 20000
    assert int(row[L.EV_ASK_PX + 4]) == 20014
    ingress.close()
    assert ingress.market(tick_event()) is False
    assert engine.events.head() == 1


def test_market_reports_a_full_event_ring_instead_of_overwriting_and_publish_false_leaves_the_ring_alone():
    engine = FakeEngine(capacity=2)
    ingress = OrderedIngress(engine)
    published = [ingress.market(tick_event(price=20000 + i)) for i in range(4)]
    assert published == [True, True, False, False]
    assert engine.events.head() == 2
    assert [int(engine.events.slots[i][L.EV_LAST_PX]) for i in range(2)] == [20000, 20001]
    assert ingress.market(tick_event(), publish=False)
    assert engine.events.head() == 2


def test_a_row_narrower_than_the_stamp_columns_or_a_narrow_buffer_is_not_recorded():
    plain = load_interpreted("window_recorder").window_recorder
    for module in (plain, W):
        cursor = np.zeros(W.CURSOR_WORDS, dtype=np.int64)
        buf = np.zeros((4, W.WR_WIDTH), dtype=np.int64)
        assert module.window_record(buf, cursor, np.zeros(L.CMD_SDK_TSC, dtype=np.int64), 1) is False
        assert (
            module.window_record(
                np.zeros((4, W.WR_WIDTH - 1), dtype=np.int64), cursor, np.zeros(L.CMD_WIDTH, dtype=np.int64), 1
            )
            is False
        )
        assert module.window_count(cursor) == 0
        assert not buf.any()


def test_the_window_recorder_copies_each_stamp_to_its_column_and_wraps_at_capacity():
    plain = load_interpreted("window_recorder").window_recorder
    stamps = np.arange(1, L.CMD_WIDTH + 1, dtype=np.int64) * 11
    results = []
    for module in (plain, W):
        cursor = np.zeros(W.CURSOR_WORDS, dtype=np.int64)
        buf = np.zeros((2, W.WR_WIDTH), dtype=np.int64)
        for verdict in (7, 8, 9):
            assert module.window_record(buf, cursor, stamps, verdict) is True
        assert module.window_count(cursor) == 3
        results.append(buf.copy())
    np.testing.assert_array_equal(results[0], results[1])
    wrapped = results[0]
    assert wrapped[0, W.WR_VERDICT] == 9
    assert wrapped[1, W.WR_VERDICT] == 8
    assert wrapped[1, W.WR_SDK] == stamps[L.CMD_SDK_TSC]
    assert wrapped[1, W.WR_CMD_ID] == stamps[L.CMD_CMD_ID]
    assert wrapped[1, W.WR_R47_T1] == stamps[L.CMD_R47_T1]


def test_a_recorder_refuses_a_negative_tick_rate_and_a_dump_of_other_columns(tmp_path):
    with pytest.raises(ValueError, match="ns_per_tick must not be negative"):
        W.WindowRecorder(4, ns_per_tick=-0.5)
    path = tmp_path / "other.npz"
    np.savez(
        path,
        stamps=np.zeros((0, 1), dtype=np.int64),
        columns=np.array(["kind"]),
        ns_per_tick=np.float64(1.0),
        recorded=np.int64(0),
        capacity=np.int64(4),
    )
    with pytest.raises(ValueError, match="do not match this recorder"):
        W.load_dump(path)
    recorder = W.WindowRecorder(4, ns_per_tick=2.0)
    assert recorder.record(np.zeros(L.CMD_WIDTH, dtype=np.int64), 5)
    summary = recorder.dump(tmp_path / "ok.npz")
    stamps, rate, meta = W.load_dump(tmp_path / "ok.npz")
    assert summary == {"rows": 1, "recorded": 1, "ns_per_tick": 2.0}
    assert (stamps.shape, rate, meta) == ((1, W.WR_WIDTH), 2.0, {"recorded": 1, "capacity": 4})
    assert stamps[0, W.WR_VERDICT] == 5


@pytest.fixture
def engine(monkeypatch):
    clear_engine_env(monkeypatch)
    install_clock(monkeypatch, ManualClock())
    return HotPathEngine(
        ["TMFL6"],
        [10_000],
        LIVE_SHAPE,
        manual_clock=True,
        event_capacity=1 << 4,
        command_capacity=1 << 4,
        feedback_capacity=1 << 4,
    )


def test_the_feedback_push_and_command_cursors_agree_with_their_compiled_versions():
    plain = load_interpreted("engine").engine
    rows = []
    for module in (plain, engine_mod):
        ring = SpscRing(4, L.FB_WIDTH)
        pushed = [
            module._fb_push(ring.slots, ring.cursors, ring.mask, 1, 2, 3, 4, 5, 6, 7, 8, after_event=9)
            for _ in range(6)
        ]
        assert pushed == [True, True, True, True, False, False]
        assert module._cmd_head(ring.cursors) == 4
        module._cmd_release(ring.cursors, 3)
        assert int(ring.cursors[TAIL]) == 3
        assert module._fb_push(ring.slots, ring.cursors, ring.mask, 9, 9, 9, 9, 9, 9, 9, 9) is True
        assert int(ring.cursors[HEAD]) == 5
        rows.append(ring.slots.copy())
    np.testing.assert_array_equal(rows[0], rows[1])
    assert rows[0][1].tolist()[:9] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert rows[0][0].tolist()[:9] == [9] * 8 + [0]


def test_the_clock_rate_is_re_estimated_only_once_the_calibration_is_more_than_a_second_old(engine, monkeypatch):
    engine.ctl[R.K_CLOCK_MODE] = 0
    engine._cal_tsc = 1_000
    engine._cal_mono = 1_000_000_000
    engine.ns_per_tick = 0.5
    monkeypatch.setattr(engine, "_paired_read", lambda: (1_500, 7, 1_900_000_000))
    engine.reanchor_clock()
    assert engine.ns_per_tick == 0.5
    monkeypatch.setattr(engine, "_paired_read", lambda: (3_000, 7, 3_000_000_000))
    engine.reanchor_clock()
    assert engine.ns_per_tick == 1_000_000.0
    engine.ctl[R.K_CLOCK_MODE] = 1
    monkeypatch.setattr(engine, "_paired_read", lambda: (5_000, 7, 9_000_000_000))
    engine.reanchor_clock()
    assert engine.ns_per_tick == 1_000_000.0


class StuckThread:
    def join(self, timeout=None):
        return None

    def is_alive(self):
        return True


def test_decisions_cannot_be_enabled_nor_the_kernel_started_twice_and_a_stuck_thread_is_reported(engine):
    assert engine.take_decisions() == []
    engine._thread = StuckThread()
    with pytest.raises(RuntimeError, match="enable decisions before starting kernel"):
        engine.enable_decisions()
    with pytest.raises(RuntimeError, match="already running"):
        engine.start()
    with pytest.raises(RuntimeError, match="did not stop"):
        engine.stop(0.01)
    assert engine.ctl[R.K_STOP] == 1
    engine._thread = None
    engine.stop()


def test_the_kernel_thread_pins_itself_to_the_requested_cpu_and_stops_on_request(engine, monkeypatch):
    pinned: list[tuple[int, set[int]]] = []
    monkeypatch.setattr(engine_mod.os, "sched_setaffinity", lambda pid, cpus: pinned.append((pid, set(cpus))))
    engine.start(cpu=3)
    engine.stop()
    assert pinned == [(0, {3})]
    assert engine._thread is None
    assert engine.ctl[R.K_STOP] == 1


def test_a_packed_book_given_as_a_dict_reaches_the_event_ring_and_a_fault_latches_the_control_word(monkeypatch):
    clear_engine_env(monkeypatch)
    install_clock(monkeypatch, ManualClock())
    ring = SpscRing(4, L.EVENT_WIDTH)
    packer = QuotePacker(ring, {"TMFL6": 0}, [10_000])
    seq = packer.push_payload(
        {"code": "TMFL6", "bid_price": [2.0, 1.9], "bid_volume": [5, 6], "ask_price": [2.1], "ask_volume": [7]}
    )
    row = ring.slots[0]
    assert seq == 1
    assert (int(row[L.EV_KIND]), int(row[L.EV_N_BID]), int(row[L.EV_N_ASK])) == (L.KIND_BIDASK, 2, 1)
    assert (int(row[L.EV_BID_PX]), int(row[L.EV_ASK_PX]), int(row[L.EV_ASK_QTY])) == (20_000, 21_000, 7)
    plain = load_interpreted("ingest").ingest
    control, _ = R.new_control(1)
    assert control[R.K_INGRESS_FAULT] == 0
    plain.latch_ingress_fault(control)
    assert control[R.K_INGRESS_FAULT] == 1


def test_the_packer_module_refuses_to_load_when_the_callback_stamp_is_not_next_to_the_local_timestamp(monkeypatch):
    monkeypatch.setattr(L, "EV_CB_TSC", L.EV_LOCAL_TS + 2)
    spec = importlib.util.spec_from_file_location("ingest_probe_module", ingest_mod.__file__)
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(ImportError, match="right after EV_LOCAL_TS"):
        spec.loader.exec_module(module)


def test_an_event_that_is_neither_a_tick_nor_a_book_changes_no_book():
    plain = load_interpreted("lob").lob
    for module in (plain, lob_mod):
        books, imbalance = lob_mod.new_books(1)
        event = np.zeros(L.EVENT_WIDTH, dtype=np.int64)
        event[L.EV_KIND] = 99
        event[L.EV_EXCH_TS] = 5
        assert module.lob_apply(books, imbalance, event) == module.STATS_NONE
        assert not books.any()
        assert not imbalance.any()


def test_the_pairable_registry_ids_skip_entries_without_a_usable_id():
    entries = [
        {"id": 5},
        {"id": ""},
        {"enabled": False, "id": "OFF"},
        "not a mapping",
        {"id": "B"},
        {"id": "R47_MAKER_TMF"},
        {"id": "R47_MAKER_TMF", "contract_families": ["TMF"]},
    ]
    assert r47_pairable_ids(entries) == ["B", "R47_MAKER_TMF"]


def seeded_arena():
    return Lg.new_ledger(1, 2, 64, 64, 64, 64)


def open_journal(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    return HotpathJournal(str(tmp_path / "j.ring"), str(tmp_path / "seg"), mlock_policy="warn", fsync=False)


@pytest.mark.parametrize("quantity", [2**63, -(2**63), 2**64])
def test_a_snapshot_quantity_outside_int64_is_refused_before_anything_is_seeded(tmp_path, quantity):
    journal = open_journal(tmp_path)
    arena = seeded_arena()
    with pytest.raises(ValueError, match="outside int64"):
        seed_from_broker_snapshot(journal, arena, {"TMFA": quantity}, ("TMFA", "TMFB"), ts_ns=1)
    assert journal.state_seq == 0
    journal.close(drain=False)


def test_a_strategy_index_outside_the_ledger_is_refused(tmp_path):
    journal = open_journal(tmp_path)
    arena = seeded_arena()
    for strategy_idx in (1, -1):
        with pytest.raises(ValueError, match=f"strategy index {strategy_idx} is outside the ledger"):
            seed_from_broker_snapshot(journal, arena, {}, ("TMFA", "TMFB"), ts_ns=1, strategy_idx=strategy_idx)
    assert journal.state_seq == 0
    journal.close(drain=False)
