"""Admission-window stamps on the compiled command ring and the consumer helper take_cmd.

Command rows are 32 words wide. emit_intents reads CMD_T0_TSC at the top of the per-intent loop (before
risk) and the writer reads CMD_DONE_TSC (t1) just before it publishes; take_cmd copies one published row
into a caller-owned row, stamps CMD_TAKE_TSC there, and releases the slot with one release store. The
consumer never writes the producer's slot, so the ring keeps CMD_TAKE_TSC at zero.

Order-window stamps: QuotePacker carries the broker callback's stamp in EV_CB_TSC, the kernel copies it to
CMD_CB_TSC and brackets R47 with CMD_R47_T0/CMD_R47_T1; the consumer stamps CMD_VERDICT_TSC (nogil),
CMD_GIL_TSC and CMD_SDK_TSC into its own row only, and the WindowRecorder keeps a fixed ring of them.
"""

from __future__ import annotations

import threading
from typing import Any

import numpy as np
import pytest
from numba import njit

from hft_platform.hotpath import layout as L
from hft_platform.hotpath import risk as R
from hft_platform.hotpath import window_recorder as WR
from hft_platform.hotpath._intrinsics import cpu_relax, read_tsc
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.kernel import take_cmd, write_cmd, write_cmd_traced
from hft_platform.hotpath.ring import HEAD, TAIL, SpscRing, ring_claim, ring_publish
from hft_platform.order.command_consumer import (
    V_ABORT_HALT,
    V_GO,
    AdapterOrderBuilder,
    CommandConsumer,
    take_checked,
)
from scripts.roadmap import theshow_window as TW
from tests.unit.hotpath._r47_lockstep import (
    MS,
    PRICE_SCALE,
    SYMBOL,
    ManualClock,
    clear_engine_env,
    install_clock,
    make_bidask,
    open_risk,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]

SHAPE: dict[str, Any] = {
    "spread_threshold_pts": 5,
    "quote_cooldown_ms": 0,
    "stale_quote_max_ticks": 10,
    "qi_skew_threshold": 0.10,
    "qi_widen_ticks": 1,
    "max_pos": 8,
    "pe_danger_threshold": 0.0,
    "pe_window": 100,
    "queue_cancel_threshold": 1.0,
    "mfg_skew_z_threshold": 100.0,
    "mfg_ema_alpha": 0.01,
    "toxicity_max": 9999,
}

SPIN_BUDGET = 100_000_000
STAMPED = (L.CMD_T0_TSC, L.CMD_DONE_TSC, L.CMD_TAKE_TSC)
PRODUCER_WINDOW = (L.CMD_CB_TSC, L.CMD_INGEST_TSC, L.CMD_R47_T0, L.CMD_R47_T1, L.CMD_T0_TSC, L.CMD_DONE_TSC)
CONSUMER_WORDS = (L.CMD_TAKE_TSC, L.CMD_VERDICT_TSC, L.CMD_GIL_TSC, L.CMD_SDK_TSC)
FULL_WINDOW = (*PRODUCER_WINDOW, *CONSUMER_WORDS)


class _Rig:
    """A kernel on a manual clock with open risk; book() feeds a wide book and the kernel applies it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clear_engine_env(monkeypatch)
        self.clock = ManualClock()
        install_clock(monkeypatch, self.clock)
        self.eng = HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            SHAPE,
            manual_clock=True,
            event_capacity=1 << 6,
            command_capacity=1 << 6,
            feedback_capacity=1 << 6,
        )
        open_risk(self.eng)
        self.packer = QuotePacker(self.eng.events, self.eng.symbol_ids, self.eng.scales)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        self.eng.drain()

    def book(self, mid: int, half: int = 3, cb_tsc: int = 0) -> None:
        self.clock.advance(10 * MS)
        self.eng.set_clock(self.clock.wall, self.clock.mono)
        bids = [(mid - half - k, 3) for k in range(5)]
        asks = [(mid + half + 1 + k, 2) for k in range(5)]
        assert self.packer.push_payload(make_bidask(self.clock.wall, bids, asks), cb_tsc=cb_tsc)
        self.eng.drain()

    def take_all(self) -> list[tuple[int, np.ndarray]]:
        ring = self.eng.cmds
        out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
        taken: list[tuple[int, np.ndarray]] = []
        while True:
            idx = int(take_cmd(ring.slots, ring.cursors, ring.mask, out))
            if idx < 0:
                return taken
            taken.append((idx, out.copy()))


def _prepare(rig: _Rig, scenario: str) -> tuple[int, int]:
    """Put the kernel into one scenario; return the command kind it must publish and the mid of the next book."""
    if scenario == "new":
        return L.OP_NEW, 33_000
    if scenario == "reject":
        rig.eng.ctl[R.K_TRADING_ENABLED] = 0
        return L.OP_REJECT, 33_000
    if scenario == "unresolved":
        rig.eng.rk[0, R.RK_VALID] = 0
        return L.OP_REJECT, 33_000
    rig.book(33_000)
    assert [int(row[L.CMD_KIND]) for _, row in rig.take_all()] == [L.OP_NEW, L.OP_NEW]
    assert rig.eng.push_feedback(L.FBK_TRACKED, 0, v0=1, v1=1)
    if scenario == "cancel":
        return L.OP_CANCEL_SIDE, 33_001
    return L.OP_CANCEL_SIDE_STALE, 33_030


def _row(seq: int) -> np.ndarray:
    row = np.arange(L.CMD_WIDTH, dtype=np.int64) + 1000 * (seq + 1)
    row[L.CMD_TAKE_TSC] = 0
    return row


def _publish(ring: SpscRing, seq: int) -> np.ndarray:
    head = ring_claim(ring.cursors, ring.mask)
    assert head >= 0
    row = _row(seq)
    ring.slots[head & ring.mask] = row
    ring_publish(ring.cursors, head)
    return row


def test_command_row_is_32_words_and_the_stamp_columns_do_not_overlap_other_fields() -> None:
    columns = {
        name: value
        for name, value in vars(L).items()
        if name.startswith("CMD_") and name not in {"CMD_WIDTH", "CMD_VIEW_WIDTH"}
    }
    assert L.CMD_WIDTH == 32
    assert len(set(columns.values())) == len(columns)
    assert max(columns.values()) < L.CMD_WIDTH
    assert (L.CMD_DONE_TSC, L.CMD_T0_TSC, L.CMD_TAKE_TSC) == (15, 16, 17)
    assert L.CMD_VIEW_WIDTH == L.CMD_TAKE_TSC + 1


def test_engine_command_ring_slots_are_32_int64_words_when_built(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch)
    slots = rig.eng.cmds.slots
    assert rig.eng.cmds.width == L.CMD_WIDTH == slots.shape[1] == 32
    assert slots.dtype == np.int64
    assert slots.shape[1] * slots.itemsize == 256


@pytest.mark.parametrize("scenario", ["new", "reject", "unresolved", "cancel", "cancel_stale"])
def test_every_command_kind_carries_t0_then_t1_then_take_when_the_kernel_publishes_it(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    rig = _Rig(monkeypatch)
    expected_kind, mid = _prepare(rig, scenario)
    cb = int(read_tsc())
    rig.book(mid, cb_tsc=cb)
    taken = rig.take_all()
    kinds = [int(row[L.CMD_KIND]) for _, row in taken]
    assert expected_kind in kinds
    for idx, row in taken:
        t0, t1, take = (int(row[c]) for c in STAMPED)
        assert 0 < t0 <= t1 <= take, f"{scenario} seq {idx}: t0={t0} t1={t1} take={take}"
        chain = [int(row[c]) for c in PRODUCER_WINDOW]
        assert chain[0] == cb
        assert all(0 < a <= b for a, b in zip(chain, chain[1:])), f"{scenario} seq {idx}: {chain}"
        assert int(rig.eng.cmds.slots[idx & rig.eng.cmds.mask][L.CMD_TAKE_TSC]) == 0


def test_take_commands_views_carry_t0_and_done_stamps_and_one_shared_take_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch)
    rig.book(33_000)
    views = rig.eng.take_commands()
    assert [v.kind for v in views] == [L.OP_NEW, L.OP_NEW]
    assert all(0 < v.t0_tsc <= v.done_tsc <= v.take_tsc for v in views)
    assert len({v.take_tsc for v in views}) == 1
    assert rig.eng.cmds.depth() == 0
    assert rig.eng.take_commands() == []


def test_write_cmd_from_a_writer_without_an_intent_loop_stamps_t1_and_leaves_t0_unstamped() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    g = np.zeros(256, dtype=np.int64)
    accepted = write_cmd(
        ring.slots, ring.cursors, ring.mask, g, L.OP_NEW, 0, 0, 1_000_000, 1, 7, 7, 0, 0, 0, 0, 0, 0, 0, 0
    )
    row = ring.slots[0]
    assert accepted
    assert int(ring.cursors[HEAD]) == 1
    assert int(row[L.CMD_T0_TSC]) == 0
    assert int(row[L.CMD_DONE_TSC]) > 0
    assert int(row[L.CMD_TAKE_TSC]) == 0
    assert not row[L.CMD_VIEW_WIDTH :].any()


def test_take_cmd_copies_the_row_stamps_take_and_releases_the_slot_exactly_once() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    published = _publish(ring, 0)
    out = np.full(L.CMD_WIDTH, -7, dtype=np.int64)
    idx = take_cmd(ring.slots, ring.cursors, ring.mask, out)
    expected = published.copy()
    expected[L.CMD_TAKE_TSC] = out[L.CMD_TAKE_TSC]
    assert idx == 0
    np.testing.assert_array_equal(out, expected)
    assert out[L.CMD_TAKE_TSC] > 0
    assert (ring.head(), ring.tail()) == (1, 1)
    np.testing.assert_array_equal(ring.slots[0], published)
    again = out.copy()
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    np.testing.assert_array_equal(out, again)
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_on_an_empty_ring_returns_minus_one_and_touches_nothing() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    out = np.full(L.CMD_WIDTH, -7, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    assert (out == -7).all()
    assert (ring.head(), ring.tail()) == (0, 0)


def test_take_cmd_does_not_return_a_row_that_is_written_but_not_yet_published() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    head = ring_claim(ring.cursors, ring.mask)
    ring.slots[head & ring.mask][: L.CMD_WIDTH // 2] = 5
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -1
    assert not out.any()
    ring.slots[head & ring.mask] = _row(0)
    ring_publish(ring.cursors, head)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == 0
    assert out[L.CMD_KIND] == _row(0)[L.CMD_KIND]
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_refuses_an_undersized_out_row_and_leaves_the_slot_published() -> None:
    ring = SpscRing(8, L.CMD_WIDTH)
    published = _publish(ring, 0)
    short = np.full(L.CMD_WIDTH - 1, -7, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, short) == -2
    assert (short == -7).all()
    assert (ring.head(), ring.tail()) == (1, 0)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == 0
    assert out[L.CMD_AUX1] == published[L.CMD_AUX1]
    assert (ring.head(), ring.tail()) == (1, 1)


def test_take_cmd_refuses_a_ring_too_narrow_for_the_take_stamp_and_leaves_the_slot_published() -> None:
    ring = SpscRing(8, L.CMD_TAKE_TSC)
    head = ring_claim(ring.cursors, ring.mask)
    ring_publish(ring.cursors, head)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == -2
    assert not out.any()
    assert (ring.head(), ring.tail()) == (1, 0)


def test_take_cmd_returns_rows_in_publish_order_across_the_wrap_when_the_ring_is_small() -> None:
    ring = SpscRing(4, L.CMD_WIDTH)
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    for seq in range(10):
        published = _publish(ring, seq)
        assert take_cmd(ring.slots, ring.cursors, ring.mask, out) == seq
        assert np.array_equal(out[: L.CMD_TAKE_TSC], published[: L.CMD_TAKE_TSC])
        assert np.array_equal(out[L.CMD_TAKE_TSC + 1 :], published[L.CMD_TAKE_TSC + 1 :])
    assert (ring.head(), ring.tail()) == (10, 10)


@njit(nogil=True)
def _produce_rows(slots, cursors, mask, n, spin_budget):
    """Publish n self-checking rows (word j of row i is i * 64 + j); -1 when the ring never drains."""
    for i in range(n):
        head = ring_claim(cursors, mask)
        spins = 0
        while head < 0:
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            head = ring_claim(cursors, mask)
        row = slots[head & mask]
        for j in range(row.shape[0]):
            row[j] = i * 64 + j
        row[L.CMD_TAKE_TSC] = 0
        ring_publish(cursors, head)
    return 0


@njit(nogil=True)
def _take_rows(slots, cursors, mask, n, spin_budget):
    """Take n rows; returns the number of torn, repeated, skipped or unstamped rows, or -1 on timeout."""
    out = np.zeros(slots.shape[1], dtype=np.int64)
    bad = 0
    got = 0
    spins = 0
    while got < n:
        idx = take_cmd(slots, cursors, mask, out)
        if idx < 0:
            spins += 1
            if spins > spin_budget:
                return -1
            cpu_relax()
            continue
        spins = 0
        base = out[0]
        if idx != got or base != got * 64:
            bad += 1
        for j in range(slots.shape[1]):
            if j != L.CMD_TAKE_TSC and out[j] != base + j:
                bad += 1
        if out[L.CMD_TAKE_TSC] <= 0:
            bad += 1
        got += 1
    return bad


def test_take_cmd_hands_every_row_out_once_and_whole_when_a_producer_laps_a_small_ring() -> None:
    n = 100_000
    ring = SpscRing(8, L.CMD_WIDTH)
    warm = SpscRing(8, L.CMD_WIDTH)
    assert _produce_rows(warm.slots, warm.cursors, warm.mask, 0, 1) == 0
    assert _take_rows(warm.slots, warm.cursors, warm.mask, 0, 1) == 0
    results: dict[str, int] = {}

    def produce() -> None:
        results["produced"] = int(_produce_rows(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    def consume() -> None:
        results["bad"] = int(_take_rows(ring.slots, ring.cursors, ring.mask, n, SPIN_BUDGET))

    threads = [threading.Thread(target=produce), threading.Thread(target=consume)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20.0)
    assert not any(t.is_alive() for t in threads)
    assert results == {"produced": 0, "bad": 0}
    assert (ring.head(), ring.tail()) == (n, n)


def _consumer(rig: _Rig, recorder: WR.WindowRecorder | None, sent: list[Any], aborted: list[Any]) -> CommandConsumer:
    return CommandConsumer.from_engine(
        rig.eng,
        builder=AdapterOrderBuilder("R47", rig.eng.symbols),
        dispatch=sent.append,
        on_abort=aborted.append,
        recorder=recorder,
    )


def _ordered(values: list[int]) -> bool:
    return all(0 < a <= b for a, b in zip(values, values[1:]))


def test_order_window_layout_uses_reserved_words_and_the_event_callback_word_is_free() -> None:
    assert (L.CMD_CB_TSC, L.CMD_R47_T0, L.CMD_R47_T1) == (18, 19, 20)
    assert (L.CMD_VERDICT_TSC, L.CMD_GIL_TSC, L.CMD_SDK_TSC) == (21, 22, 23)
    assert L.CMD_SDK_TSC < L.CMD_WIDTH
    events = {name: value for name, value in vars(L).items() if name.startswith("EV_")}
    assert L.EV_CB_TSC == L.EV_LOCAL_TS + 1 < L.EVENT_WIDTH
    assert list(events.values()).count(L.EV_CB_TSC) == 1


def test_quote_packer_writes_the_callback_stamp_into_the_event_row_and_zero_when_unstamped() -> None:
    ring = SpscRing(8, L.EVENT_WIDTH)
    packer = QuotePacker(ring, {SYMBOL: 0}, [PRICE_SCALE])
    cb = int(read_tsc())
    assert packer.push_bidask(SYMBOL, None, [100.0], [1], [101.0], [1], cb)
    assert packer.push_tick(SYMBOL, None, 100.0, 1, cb_tsc=cb + 1)
    assert packer.push_bidask(SYMBOL, None, [100.0], [1], [101.0], [1])
    assert packer.push_tick(SYMBOL, None, 100.0, 1)
    rows = ring.slots[:4]
    assert [int(v) for v in rows[:, L.EV_CB_TSC]] == [cb, cb + 1, 0, 0]
    assert all(0 < int(r[L.EV_CB_TSC]) <= int(r[L.EV_INGEST_TSC]) for r in rows[:2])
    assert not rows[:, L.EV_CB_TSC + 1 : L.EV_SOURCE_SEQ].any()
    assert [int(v) for v in rows[:, L.EV_SOURCE_SEQ]] == [1, 2, 3, 4]


def test_kernel_commands_carry_r47_stamps_and_a_zero_callback_stamp_when_the_event_was_unstamped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch)
    rig.book(33_000)
    taken = rig.take_all()
    assert [int(row[L.CMD_KIND]) for _, row in taken] == [L.OP_NEW, L.OP_NEW]
    for _, row in taken:
        assert int(row[L.CMD_CB_TSC]) == 0
        assert _ordered([int(row[c]) for c in PRODUCER_WINDOW[1:]])


def test_write_cmd_clears_stale_producer_stamps_when_it_reuses_a_slot() -> None:
    ring = SpscRing(1, L.CMD_WIDTH)
    g = np.zeros(256, dtype=np.int64)
    assert write_cmd_traced(
        ring.slots, ring.cursors, ring.mask, g, L.OP_NEW, 0, 0, 1, 1, 7, 7, 0, 0, 0, 0, 0, 0, 0, 0, 5, 11, 12, 13
    )
    traced = ring.slots[0].copy()
    assert [int(traced[c]) for c in (L.CMD_T0_TSC, L.CMD_CB_TSC, L.CMD_R47_T0, L.CMD_R47_T1)] == [5, 11, 12, 13]
    ring.cursors[TAIL] = ring.cursors[HEAD]
    assert write_cmd(ring.slots, ring.cursors, ring.mask, g, L.OP_NEW, 0, 0, 1, 1, 8, 8, 0, 0, 0, 0, 0, 0, 0, 0)
    row = ring.slots[0]
    assert int(row[L.CMD_INTENT_ID]) == 8
    assert not row[L.CMD_VIEW_WIDTH :].any()


def test_consumer_stamps_verdict_gil_and_sdk_in_path_order_and_never_in_the_ring_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch)
    recorder = WR.WindowRecorder(8, ns_per_tick=1.0)
    sent: list[Any] = []
    aborted: list[Any] = []
    consumer = _consumer(rig, recorder, sent, aborted)
    cb = int(read_tsc())
    rig.book(33_000, cb_tsc=cb)
    assert consumer.step() == V_GO
    assert consumer.step() == V_GO
    assert len(sent) == 2 and aborted == []
    rows = recorder.snapshot()
    assert rows.shape == (2, WR.WR_WIDTH)
    for rec in rows:
        assert int(rec[WR.WR_KIND]) == L.OP_NEW and int(rec[WR.WR_VERDICT]) == V_GO
        chain = [int(rec[c]) for c in TW.STAMPS]
        assert chain[0] == cb
        assert _ordered(chain), chain
    slots = rig.eng.cmds.slots[:2]
    assert not slots[:, list(CONSUMER_WORDS)].any()
    assert (slots[:, L.CMD_CB_TSC] == cb).all()


def test_consumer_leaves_the_sdk_stamp_zero_when_a_new_is_aborted_before_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = _Rig(monkeypatch)
    recorder = WR.WindowRecorder(8)
    sent: list[Any] = []
    aborted: list[Any] = []
    consumer = _consumer(rig, recorder, sent, aborted)
    rig.book(33_000, cb_tsc=int(read_tsc()))
    rig.eng.ctl[R.K_SG_STATE] = R.SG_HALT
    assert consumer.step() == V_ABORT_HALT
    rec = recorder.snapshot()[0]
    assert sent == [] and len(aborted) == 1
    assert int(rec[WR.WR_VERDICT]) == V_ABORT_HALT
    assert 0 < int(rec[WR.WR_TAKE]) <= int(rec[WR.WR_VERDICT_TSC]) <= int(rec[WR.WR_GIL])
    assert int(rec[WR.WR_SDK]) == 0
    report = TW.report(recorder.snapshot(), 1.0)
    assert report["counts"]["measured"] == 0 and report["counts"]["new_not_go"] == 1


def test_take_checked_skips_the_verdict_stamp_when_the_row_is_too_narrow_for_it() -> None:
    ring = SpscRing(4, L.CMD_TAKE_TSC + 1)
    head = ring_claim(ring.cursors, ring.mask)
    ring.slots[head & ring.mask][L.CMD_KIND] = L.OP_CANCEL_SIDE
    ring_publish(ring.cursors, head)
    out = np.zeros(L.CMD_TAKE_TSC + 1, dtype=np.int64)
    ctl, _ = R.new_control(1)
    assert take_checked(ring.slots, ring.cursors, ring.mask, out, ctl, np.zeros(4), 0) == V_GO
    assert int(out[L.CMD_TAKE_TSC]) > 0
    assert (ring.head(), ring.tail()) == (1, 1)


def test_window_recorder_overwrites_the_oldest_row_and_keeps_its_preallocated_buffer() -> None:
    recorder = WR.WindowRecorder(4)
    buf = recorder.buf
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    for i in range(1, 7):
        row[L.CMD_CMD_ID] = i
        row[L.CMD_SDK_TSC] = 100 + i
        assert recorder.record(row, V_GO)
    rows = recorder.snapshot()
    assert recorder.buf is buf and buf.shape == (4, WR.WR_WIDTH)
    assert recorder.count == 6
    assert [int(v) for v in rows[:, WR.WR_CMD_ID]] == [4, 5, 6]
    assert [int(v) for v in rows[:, WR.WR_SDK]] == [104, 105, 106]


def test_window_recorder_refuses_a_row_too_narrow_for_the_consumer_stamps() -> None:
    recorder = WR.WindowRecorder(4)
    assert not recorder.record(np.zeros(L.CMD_SDK_TSC, dtype=np.int64), V_GO)
    assert recorder.count == 0
    assert recorder.snapshot().shape == (0, WR.WR_WIDTH)
    with pytest.raises(ValueError):
        WR.WindowRecorder(3)


def _synthetic_row(cmd_id: int, base: int, kind: int = L.OP_NEW) -> np.ndarray:
    row = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    row[L.CMD_KIND] = kind
    row[L.CMD_CMD_ID] = cmd_id
    for step, col in enumerate(FULL_WINDOW):
        row[col] = base + 10 * step
    row[L.CMD_R47_T1] = row[L.CMD_R47_T0] + 7
    row[L.CMD_GIL_TSC] = row[L.CMD_VERDICT_TSC] + 3
    row[L.CMD_SDK_TSC] = row[L.CMD_GIL_TSC] + 20
    return row


def test_theshow_window_subtracts_the_gil_wait_and_the_r47_call_from_callback_to_sdk(tmp_path: Any) -> None:
    recorder = WR.WindowRecorder(8, ns_per_tick=2.0)
    for i in range(3):
        assert recorder.record(_synthetic_row(i + 1, 1000 * (i + 1)), V_GO)
    assert recorder.record(_synthetic_row(9, 9000, kind=L.OP_CANCEL_SIDE), V_GO)
    unstamped = _synthetic_row(10, 10_000)
    unstamped[L.CMD_CB_TSC] = 0
    assert recorder.record(unstamped, V_GO)
    path = tmp_path / "window.npz"
    assert recorder.dump(path)["rows"] == 5
    stamps, rate, meta = WR.load_dump(path)
    assert rate == 2.0 and meta == {"recorded": 5, "capacity": 8}
    rows, counts = TW.select_new(stamps)
    assert counts == {"rows": 5, "new": 4, "new_not_go": 0, "new_unstamped": 1, "measured": 3}
    ticks = TW.window_ticks(rows)
    raw = rows[:, WR.WR_SDK] - rows[:, WR.WR_CB]
    assert (ticks["raw"] == raw).all()
    assert (ticks["window"] == raw - 3 - 7).all()
    assert (ticks["r47"] == 7).all() and (ticks["verdict_gil"] == 3).all() and (ticks["gil_sdk"] == 20).all()
    report = TW.report(stamps, rate)
    assert report["windows"]["window"]["p50_ns"] == float(ticks["window"][0]) * 2.0
    assert report["out_of_order"] == 0
    assert TW.main([str(path)]) == 0
