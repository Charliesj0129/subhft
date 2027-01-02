"""The kernel, R47, LOB, risk and ring bodies run as plain Python and agree with the compiled kernel."""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from hft_platform.hotpath import kernel, lob, r47, ring, risk
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.engine import HotPathEngine
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

(
    EV_SLOTS,
    EV_CUR,
    EV_MASK,
    FB_SLOTS,
    FB_CUR,
    FB_MASK,
    BOOKS,
    IMB,
    ST,
    FL,
    PE_Q,
    PE_DQ,
    PE_CNT,
    PE_TAB,
    G,
    CF,
    CFF,
    CTL,
    RK,
    IB,
    CMDS,
    CMD_CUR,
    CMD_MASK,
    CLK,
) = range(24)

PARAMS = {
    "spread_threshold_pts": 5,
    "max_pos": 3,
    "quote_cooldown_ms": 0,
    "queue_cancel_threshold": 1.0,
    "pe_danger_threshold": 0.0,
    "toxicity_max": 9999,
}
WALL0 = 1_800_000_000_000_000_000
MONO0 = 1_000_000_000_000
MID0 = 200_000_000
TICK = 10_000
STAMPS = (L.CMD_DONE_TSC, L.CMD_T0_TSC, L.CMD_R47_T0, L.CMD_R47_T1)
FEEDBACK_KINDS = (
    L.FBK_FILL,
    L.FBK_TERMINAL,
    L.FBK_RISK_FEEDBACK,
    L.FBK_GAP,
    L.FBK_CTX_POS,
    L.FBK_TRACKED,
    L.FBK_SYMBOL_ENABLE,
    L.FBK_NET_POS,
    L.FBK_FEATURE_FLAGS,
    L.FBK_R47_POSITION,
    L.FBK_R47_PENDING,
    L.FBK_R47_QUOTES,
    L.FBK_R47_CLOCK,
    99,
)


@pytest.fixture(scope="module")
def interpreted(compiled_kernels):
    return load_interpreted("lob", "r47", "risk", "ring", "kernel")


@pytest.fixture(scope="module")
def engine(compiled_kernels):
    return HotPathEngine(
        ["TMFL6", "TMFM6"],
        [10_000, 10_000],
        PARAMS,
        manual_clock=True,
        event_capacity=64,
        command_capacity=32,
        feedback_capacity=32,
    )


def copies(engine):
    return tuple(x.copy() if isinstance(x, np.ndarray) else x for x in engine._args())


def open_control(args, wall=WALL0, mono=MONO0):
    ctl, rk, st = args[CTL], args[RK], args[ST]
    ctl[risk.K_TRADING_ENABLED] = 1
    ctl[risk.K_MAX_LOTS] = 10**9
    ctl[risk.K_DL_OPEN_OK] = 1
    ctl[risk.K_DL_VALID_UNTIL] = 2**62
    ctl[risk.K_DL_BOUNDARY] = 2**62
    ctl[risk.K_PUBLISH_MAX_AGE] = 2**62
    ctl[risk.K_NOW_WALL] = wall
    ctl[risk.K_NOW_MONO] = mono
    rk[:, risk.RK_VALID] = 1
    rk[:, risk.RK_PRICE_CAP] = 10**15
    rk[:, risk.RK_MAX_NOTIONAL] = 10**17
    rk[:, risk.RK_PER_SYM_NOTIONAL] = 10**17
    rk[:, risk.RK_MULT] = 10
    st[:, r47.ST_ENABLED] = 1


def assert_same(left, right):
    for index, (a, b) in enumerate(zip(left, right, strict=True)):
        if not isinstance(a, np.ndarray):
            assert a == b
            continue
        if index == CMDS:
            a, b = a.copy(), b.copy()
            a[:, list(STAMPS)] = 0
            b[:, list(STAMPS)] = 0
        np.testing.assert_array_equal(a, b)


def push_event(args, ev):
    head = int(args[EV_CUR][ring.HEAD])
    args[EV_SLOTS][head & args[EV_MASK]] = ev
    args[EV_CUR][ring.HEAD] = head + 1


def push_feedback(args, kind, sym, side=0, qty=0, remaining=0, flags=0, v0=0, v1=0, after=0):
    head = int(args[FB_CUR][ring.HEAD])
    row = args[FB_SLOTS][head & args[FB_MASK]]
    row[:] = 0
    row[L.FB_KIND], row[L.FB_SYM], row[L.FB_SIDE], row[L.FB_QTY] = kind, sym, side, qty
    row[L.FB_REMAINING], row[L.FB_FLAGS], row[L.FB_V0], row[L.FB_V1] = remaining, flags, v0, v1
    row[L.FB_AFTER_EVENT] = after
    args[FB_CUR][ring.HEAD] = head + 1


def bidask(mid, spread, n_bid, n_ask, rng, exch_ts, sym=0):
    ev = np.zeros(L.EVENT_WIDTH, np.int64)
    ev[L.EV_KIND], ev[L.EV_SYM], ev[L.EV_EXCH_TS] = L.KIND_BIDASK, sym, exch_ts
    ev[L.EV_N_BID], ev[L.EV_N_ASK] = n_bid, n_ask
    for k in range(n_bid):
        ev[L.EV_BID_PX + k] = mid - spread // 2 - k * TICK
        ev[L.EV_BID_QTY + k] = int(rng.integers(0, 20))
    for k in range(n_ask):
        ev[L.EV_ASK_PX + k] = mid + (spread + 1) // 2 + k * TICK
        ev[L.EV_ASK_QTY + k] = int(rng.integers(0, 20))
    return ev


def tick(price, qty, exch_ts, direction=None, sym=0):
    ev = np.zeros(L.EVENT_WIDTH, np.int64)
    ev[L.EV_KIND], ev[L.EV_SYM], ev[L.EV_EXCH_TS] = L.KIND_TICK, sym, exch_ts
    ev[L.EV_LAST_PX], ev[L.EV_LAST_QTY] = price, qty
    if direction is not None:
        ev[L.EV_N_ASK], ev[L.EV_N_BID] = 1, direction
    return ev


def random_event(rng, seq, mid, wall):
    sym = int(rng.integers(0, 2))
    exch_ts = [seq + 1, seq + 1, 0, max(1, seq - 3)][int(rng.integers(0, 4))]
    roll = rng.random()
    if roll < 0.55:
        spread = int(rng.choice([0, -TICK, TICK, 3 * TICK, 6 * TICK, 12 * TICK]))
        ev = bidask(
            mid,
            spread,
            int(rng.choice([0, 1, 2, 5], p=[0.1, 0.5, 0.2, 0.2])),
            int(rng.choice([0, 1, 2, 5], p=[0.1, 0.5, 0.2, 0.2])),
            rng,
            exch_ts,
            sym,
        )
        if rng.random() < 0.08:
            ev[L.EV_BID_PX] = 0
    elif roll < 0.95:
        direction = int(rng.choice([-1, 0, 1])) if rng.random() < 0.3 else None
        ev = tick(mid + int(rng.integers(-3, 4)) * TICK, int(rng.integers(0, 6)), exch_ts, direction, sym)
    else:
        ev = tick(mid, 1, exch_ts, None, sym)
        ev[L.EV_KIND] = int(rng.choice([0, 3, 9]))
    ev[L.EV_SOURCE_SEQ] = seq
    ev[L.EV_INGEST_TSC] = 1000 + seq
    ev[L.EV_CB_TSC] = 2000 + seq if rng.random() < 0.5 else 0
    ev[L.EV_LOCAL_TS] = 0 if rng.random() < 0.6 else wall - int(rng.integers(0, 2_000_000_000))
    return ev


def random_feedback(rng, args, tail, n_events):
    kind = int(rng.choice(FEEDBACK_KINDS))
    sym = -1 if kind == L.FBK_FEATURE_FLAGS and rng.random() < 0.5 else int(rng.integers(0, 2))
    flags_pool = (0, L.FBF_SKIP_DECREMENT, L.FBF_WAS_APPROVED, L.FBF_SIDE_NONE, L.FBF_WAS_APPROVED | L.FBF_SIDE_NONE)
    value = int(rng.integers(-3, 4))
    if kind == L.FBK_FEATURE_FLAGS:
        value = int(rng.choice([L.QUALITY_GAP, L.QUALITY_STATE_RESET, 11, 16, 0]))
    if kind in (L.FBK_R47_QUOTES, L.FBK_R47_CLOCK):
        value = int(rng.integers(0, 10**6))
    push_feedback(
        args,
        kind,
        sym,
        side=int(rng.integers(0, 2)),
        qty=int(rng.integers(0, 3)),
        remaining=int(rng.integers(-1, 3)),
        flags=int(flags_pool[int(rng.integers(0, len(flags_pool)))]),
        v0=value,
        v1=int(rng.integers(0, 3)),
        after=tail + int(rng.integers(0, n_events + 1)),
    )


def random_control(rng, pair, wall, mono):
    for args in pair:
        args[CTL][risk.K_NOW_WALL] = wall
        args[CTL][risk.K_NOW_MONO] = mono
    if rng.random() > 0.2:
        return
    which = int(rng.integers(0, 9))
    value = int(rng.choice([0, 1, 2, 3, 7])) if which == 0 else int(rng.integers(0, 2))
    for args in pair:
        ctl = args[CTL]
        if which == 0:
            ctl[risk.K_SG_STATE] = value
        elif which == 1:
            ctl[risk.K_POSITION_CONFLICT] = value
        elif which == 2:
            ctl[risk.K_TRADING_ENABLED] = value
        elif which == 3:
            ctl[risk.K_JOURNAL_FULL] = value
        elif which == 4:
            ctl[risk.K_INGRESS_FAULT] = value
        elif which == 5:
            ctl[risk.K_FAULT_ACK] = args[G][r47.G_FAULT]
        elif which == 6:
            ctl[risk.K_MAX_LOTS] = [1, 2, 3, 10**9][value + 2 * int(wall % 2)]
        elif which == 7:
            ctl[risk.K_BP_THR_US] = value
            ctl[risk.K_BP_START_MONO] = mono - 10_000 if value else 0
        else:
            args[RK][value, risk.RK_NET] = int(wall % 7) - 3


def drive(pair, rng, iterations, interp, seen):
    wall, mono, mid, seq = WALL0, MONO0, MID0, 0
    for _ in range(iterations):
        step = int(rng.integers(0, 2_500_000))
        wall, mono = wall + step, mono + step
        random_control(rng, pair, wall, mono)
        tail = int(pair[0][EV_CUR][ring.TAIL])
        n_events = int(rng.integers(0, 5))
        for _k in range(n_events):
            mid += int(rng.integers(-2, 3)) * TICK
            if rng.random() < 0.03:
                mid += int(rng.choice([-1, 1])) * int(rng.integers(4, 9)) * TICK
            ev = random_event(rng, seq, mid, wall)
            seq += 1
            for args in pair:
                push_event(args, ev)
        for _k in range(int(rng.integers(0, 3))):
            state = rng.bit_generator.state
            for args in pair:
                rng.bit_generator.state = state
                random_feedback(rng, args, tail, n_events)
        while pair[0][EV_CUR][ring.HEAD] > pair[0][EV_CUR][ring.TAIL]:
            limit = int(rng.integers(1, 4))
            feedback_limit = int(rng.choice([1, 2, 1 << 30]))
            done = kernel.drain(*pair[0], limit, feedback_limit)
            assert done == interp.drain(*pair[1], limit, feedback_limit)
            assert_same(*pair)
        kernel.drain(*pair[0], 0)
        interp.drain(*pair[1], 0)
        assert_same(*pair)
        head, cmd_tail = int(pair[0][CMD_CUR][ring.HEAD]), int(pair[0][CMD_CUR][ring.TAIL])
        for index in range(cmd_tail, head):
            row = pair[0][CMDS][index & pair[0][CMD_MASK]]
            seen["ops"].add(int(row[L.CMD_KIND]))
            if row[L.CMD_KIND] == L.OP_REJECT:
                seen["reasons"].add(int(row[L.CMD_REASON]))
        if rng.random() < 0.8:
            for args in pair:
                args[CMD_CUR][ring.TAIL] = head


@pytest.mark.parametrize("seed", range(6))
def test_random_event_streams_drain_identically_to_the_compiled_kernel(engine, interpreted, seed):
    pair = (copies(engine), copies(engine))
    rng = np.random.default_rng(seed)
    for args in pair:
        open_control(args)
        args[CF][r47.CF_COOLDOWN_NS] = [0, 3_000_000][seed % 2]
        args[CF][r47.CF_SPREAD_THR] = [TICK, 5 * TICK][(seed // 2) % 2]
        args[CF][r47.CF_CLS_ENABLED] = seed % 3 != 0
        args[CF][r47.CF_STALE_EVENT_NS] = [500_000_000, 1_000_000_000, 0][seed % 3]
        args[CFF][r47.CFF_MFG_Z] = 0.3
        args[CF][r47.CF_QI_ENABLED] = seed % 2
        args[CF][r47.CF_QI_WIDEN_TICKS] = 1
        args[CFF][r47.CFF_QI_THR] = 0.1
    seen = {"ops": set(), "reasons": set()}
    drive(pair, rng, 400, interpreted.kernel, seen)
    assert pair[0][G][r47.G_EVENTS] > 300
    assert pair[0][G][r47.G_QUOTES] > 0
    assert L.OP_NEW in seen["ops"] or L.OP_REJECT in seen["ops"]


def command_rows(args):
    head, tail = int(args[CMD_CUR][ring.HEAD]), int(args[CMD_CUR][ring.TAIL])
    return [args[CMDS][index & args[CMD_MASK]].copy() for index in range(tail, head)]


def quote_event(seq=1, mid=MID0, spread=6 * TICK):
    ev = bidask(mid, spread, 1, 1, np.random.default_rng(seq), seq)
    ev[L.EV_SOURCE_SEQ] = 40 + seq
    return ev


def fresh(engine):
    args = copies(engine)
    open_control(args)
    return args


def take_scenario(module, name):
    slots = np.arange(4 * L.CMD_WIDTH, dtype=np.int64).reshape(4, L.CMD_WIDTH) + 1
    cursors = np.zeros(ring.CURSOR_WORDS, np.int64)
    out = np.zeros(L.CMD_WIDTH, np.int64)
    if name == "published":
        cursors[ring.HEAD] = 1
    if name == "narrow_out":
        cursors[ring.HEAD] = 1
        out = np.zeros(L.CMD_TAKE_TSC, np.int64)
    if name == "narrow_slot":
        cursors[ring.HEAD] = 1
        slots = slots[:, : L.CMD_TAKE_TSC]
    result = module.take_cmd(slots, cursors, 3, out)
    return result, slots, cursors, out


@pytest.mark.parametrize(
    ("name", "expected", "tail"),
    [("empty", -1, 0), ("published", 0, 1), ("narrow_out", -2, 0), ("narrow_slot", -2, 0)],
)
def test_take_cmd_copies_a_published_row_and_leaves_an_unfit_one_in_place(interpreted, name, expected, tail):
    got = take_scenario(interpreted.kernel, name)
    want = take_scenario(kernel, name)
    assert got[0] == want[0] == expected
    assert got[2][ring.TAIL] == want[2][ring.TAIL] == tail
    np.testing.assert_array_equal(got[1], want[1])
    got_out, want_out = got[3].copy(), want[3].copy()
    if name == "published":
        assert got_out[L.CMD_TAKE_TSC] > 0 and want_out[L.CMD_TAKE_TSC] > 0
        assert got[1][0, L.CMD_TAKE_TSC] == L.CMD_TAKE_TSC + 1
        got_out[L.CMD_TAKE_TSC] = want_out[L.CMD_TAKE_TSC] = 0
        assert got_out[L.CMD_KIND] == 1 and got_out[L.CMD_DISPATCH_EPOCH] == L.CMD_DISPATCH_EPOCH + 1
    else:
        assert not got_out.any()
    np.testing.assert_array_equal(got_out, want_out)


def test_acknowledge_fault_publishes_the_fault_count_it_saw(interpreted):
    results = []
    for module in (interpreted.kernel, kernel):
        ctl = np.zeros(risk.K_WIDTH, np.int64)
        g = np.zeros(r47.G_WIDTH, np.int64)
        g[r47.G_FAULT] = 3
        results.append((module.acknowledge_fault(ctl, g), ctl))
    assert results[0][0] == results[1][0] == 3
    assert results[0][1][risk.K_FAULT_ACK] == results[1][1][risk.K_FAULT_ACK] == 3
    assert not kernel.is_faulted(g, results[1][1])
    assert not interpreted.kernel.is_faulted(g, results[0][1])
    g[r47.G_FAULT] = 4
    assert interpreted.kernel.is_faulted(g, results[0][1])
    results[0][1][risk.K_INGRESS_FAULT] = 1
    g[r47.G_FAULT] = 3
    assert interpreted.kernel.is_faulted(g, results[0][1])


def test_reanchored_clock_extrapolates_from_the_tsc_and_matches_the_compiled_clock(interpreted, monkeypatch):
    anchored = []
    for module in (interpreted.kernel, kernel):
        ctl = np.zeros(risk.K_WIDTH, np.int64)
        clk = np.zeros(4, np.float64)
        module.clock_reanchor(ctl, clk, 100, 5000, 7000, 0.0)
        anchored.append((ctl, clk))
    np.testing.assert_array_equal(anchored[0][0], anchored[1][0])
    np.testing.assert_array_equal(anchored[0][1], anchored[1][1])
    ctl, clk = anchored[0]
    assert ctl[risk.K_CLK_SEQ] == 2 and ctl[risk.K_TSC0] == 100
    assert (ctl[risk.K_WALL0], ctl[risk.K_MONO0]) == (5000, 7000)
    assert interpreted.kernel.clock_now(ctl, clk) == kernel.clock_now(ctl, clk) == (5000, 7000)
    interpreted.kernel.clock_reanchor(ctl, clk, 100, 5000, 7000, 0.5)
    monkeypatch.setattr(interpreted.kernel, "rdtsc", lambda: 140)
    assert interpreted.kernel.clock_now(ctl, clk) == (5020, 7020)
    ctl[risk.K_CLOCK_MODE] = 1
    ctl[risk.K_NOW_WALL], ctl[risk.K_NOW_MONO] = 11, 22
    assert interpreted.kernel.clock_now(ctl, clk) == (11, 22)
    assert kernel.clock_now(ctl, clk) == (11, 22)


def test_clock_at_reads_the_given_tsc_the_way_clock_now_reads_its_own(interpreted, monkeypatch):
    ctl = np.zeros(risk.K_WIDTH, np.int64)
    clk = np.zeros(4, np.float64)
    kernel.clock_reanchor(ctl, clk, 1_000, 5_000, 7_000, 0.372)
    monkeypatch.setattr(interpreted.kernel, "rdtsc", lambda: 987_654)
    expected = interpreted.kernel.clock_now(ctl, clk)
    assert interpreted.kernel.clock_at(ctl, clk, 987_654) == kernel.clock_at(ctl, clk, 987_654) == expected
    assert expected == (5_000 + int(986_654 * 0.372), 7_000 + int(986_654 * 0.372))
    ctl[risk.K_CLOCK_MODE] = 1
    ctl[risk.K_NOW_WALL], ctl[risk.K_NOW_MONO] = 11, 22
    assert interpreted.kernel.clock_at(ctl, clk, 987_654) == kernel.clock_at(ctl, clk, 987_654) == (11, 22)


def test_late_tick_is_ignored_by_the_book_and_matches_the_compiled_book(interpreted):
    books = []
    for module in (interpreted.lob, lob):
        state = module.new_books(1)
        module.lob_apply_one(*state, bidask(MID0, 6 * TICK, 1, 1, np.random.default_rng(0), 50))
        late = tick(MID0 + TICK, 3, 40)
        assert module.lob_apply_one(*state, late) == 0
        fresh_tick = tick(MID0 + 2 * TICK, 4, 60)
        assert module.lob_apply_one(*state, fresh_tick) == 0
        books.append(state)
    np.testing.assert_array_equal(books[0][0], books[1][0])
    assert books[0][0][0, L.BOOK_LAST_PX] == MID0 + 2 * TICK
    assert books[0][0][0, L.BOOK_EXCH_TS] == 60


def test_book_ignores_an_event_of_unknown_kind(interpreted):
    for module in (interpreted.lob, lob):
        state = module.new_books(1)
        before = state[0].copy()
        ev = tick(MID0, 1, 5)
        ev[L.EV_KIND] = 9
        assert module.lob_apply_one(*state, ev) == 0
        np.testing.assert_array_equal(state[0], before)
        assert state[1][0] == 0.0


def test_clock_read_retries_when_the_anchor_moves_during_the_read(interpreted, monkeypatch):
    ctl = np.zeros(risk.K_WIDTH, np.int64)
    clk = np.zeros(4, np.float64)
    interpreted.kernel.clock_reanchor(ctl, clk, 0, 5000, 7000, 0.0)
    fences = []

    def move_anchor():
        fences.append(1)
        if len(fences) == 1:
            interpreted.kernel.clock_reanchor(ctl, clk, 0, 6000, 8000, 0.0)

    monkeypatch.setattr(interpreted.kernel, "fence_acquire", move_anchor)
    assert interpreted.kernel.clock_now(ctl, clk) == (6000, 8000)
    assert len(fences) == 2


def test_clock_read_waits_for_a_reanchor_in_progress(interpreted, monkeypatch):
    ctl = np.zeros(risk.K_WIDTH, np.int64)
    clk = np.zeros(4, np.float64)
    interpreted.kernel.clock_reanchor(ctl, clk, 0, 5000, 7000, 0.0)
    ctl[risk.K_CLK_SEQ] = 3
    spins = []

    def finish_reanchor():
        spins.append(int(ctl[risk.K_CLK_SEQ]))
        ctl[risk.K_CLK_SEQ] += 1

    monkeypatch.setattr(interpreted.kernel, "cpu_relax", finish_reanchor)
    assert interpreted.kernel.clock_now(ctl, clk) == (5000, 7000)
    assert spins == [3]


def test_a_book_update_that_reports_no_stats_ends_the_event_before_r47(engine, interpreted, monkeypatch):
    args = fresh(engine)
    push_event(args, quote_event())
    monkeypatch.setattr(interpreted.kernel, "lob_apply", lambda books, imbalance, ev: 0)
    assert interpreted.kernel.drain(*args, 8) == 1
    assert args[G][r47.G_EVENTS] == 1 and args[G][r47.G_STATS] == 0
    assert command_rows(args) == []


def force_risk(monkeypatch, interpreted, verdict):
    monkeypatch.setattr(interpreted.kernel, "risk_decide_new", lambda *a: verdict)


def test_a_slow_verdict_is_published_as_a_slow_intent_and_keeps_the_pending_slot(engine, interpreted, monkeypatch):
    args = fresh(engine)
    push_event(args, quote_event())
    force_risk(monkeypatch, interpreted, (risk.S_OVERFLOW, 7, 9))
    assert interpreted.kernel.drain(*args, 8) == 1
    rows = command_rows(args)
    assert [int(r[L.CMD_KIND]) for r in rows] == [L.OP_SLOW_INTENT, L.OP_SLOW_INTENT]
    assert [int(r[L.CMD_SIDE]) for r in rows] == [L.SIDE_BUY, L.SIDE_SELL]
    assert [(int(r[L.CMD_REASON]), int(r[L.CMD_AUX0]), int(r[L.CMD_AUX1])) for r in rows] == [
        (risk.S_OVERFLOW, 7, 9)
    ] * 2
    assert all(r[L.CMD_PRICE] > 0 and r[L.CMD_QTY] == 1 and r[L.CMD_CMD_ID] == 0 for r in rows)
    assert args[G][r47.G_SLOW] == 2 and args[G][r47.G_FAULT] == 0
    assert (args[ST][0, r47.ST_PEND_B], args[ST][0, r47.ST_PEND_S]) == (1, 1)


def test_a_slow_intent_that_cannot_be_written_latches_the_fault_and_frees_its_pending_slot(
    engine, interpreted, monkeypatch
):
    args = fresh(engine)
    push_event(args, quote_event())
    force_risk(monkeypatch, interpreted, (risk.S_OVERFLOW, 0, 0))
    write = interpreted.kernel.write_cmd_traced

    def refuse_sell_slow_intent(cmds, cur, mask, g, op, s, side, *rest):
        if op == L.OP_SLOW_INTENT and side == L.SIDE_SELL:
            return False
        return write(cmds, cur, mask, g, op, s, side, *rest)

    monkeypatch.setattr(interpreted.kernel, "write_cmd_traced", refuse_sell_slow_intent)
    interpreted.kernel.drain(*args, 8)
    assert [int(r[L.CMD_KIND]) for r in command_rows(args)] == [L.OP_SLOW_INTENT]
    assert args[G][r47.G_FAULT] == 1 and args[G][r47.G_SLOW] == 2
    assert (args[ST][0, r47.ST_PEND_B], args[ST][0, r47.ST_PEND_S]) == (1, 0)


def test_an_approved_new_in_a_halt_that_no_longer_reduces_is_rejected_after_approval(engine, interpreted, monkeypatch):
    args = fresh(engine)
    args[CTL][risk.K_SG_STATE] = risk.SG_HALT
    push_event(args, quote_event())
    force_risk(monkeypatch, interpreted, (risk.R_OK, 0, 0))
    interpreted.kernel.drain(*args, 8)
    rows = command_rows(args)
    assert [int(r[L.CMD_KIND]) for r in rows] == [L.OP_REJECT, L.OP_REJECT]
    assert {int(r[L.CMD_REASON]) for r in rows} == {risk.R_HALT_POST_APPROVE}
    assert (args[G][r47.G_CMD_ID], args[G][r47.G_REJECT]) == (2, 2)
    assert (args[ST][0, r47.ST_PEND_B], args[ST][0, r47.ST_PEND_S]) == (0, 0)


def test_an_approved_new_that_finds_no_command_slot_is_rejected_as_ring_full(engine, interpreted, monkeypatch):
    args = fresh(engine)
    push_event(args, quote_event())
    force_risk(monkeypatch, interpreted, (risk.R_OK, 0, 0))
    write = interpreted.kernel.write_cmd_traced

    def lose_every_new(cmds, cur, mask, g, op, *rest):
        return False if op == L.OP_NEW else write(cmds, cur, mask, g, op, *rest)

    monkeypatch.setattr(interpreted.kernel, "write_cmd_traced", lose_every_new)
    interpreted.kernel.drain(*args, 8)
    rows = command_rows(args)
    assert [(int(r[L.CMD_KIND]), int(r[L.CMD_REASON])) for r in rows] == [(L.OP_REJECT, risk.R_CMD_RING_FULL)] * 2
    assert args[G][r47.G_REJECT] == 2 and (args[ST][0, r47.ST_PEND_B], args[ST][0, r47.ST_PEND_S]) == (0, 0)


def test_intent_loop_latches_a_fault_for_a_cancel_it_cannot_write_and_skips_rows_it_does_not_know(engine, interpreted):
    args = fresh(engine)
    args[CMD_CUR][ring.HEAD] = args[CMD_CUR][ring.TAIL] = 0
    args[CMD_CUR][ring.HEAD] = args[CMD_MASK]
    ib = args[IB]
    ib[:] = 0
    ib[0, r47.IB_KIND], ib[0, r47.IB_SIDE] = r47.IBK_CANCEL, L.SIDE_BUY
    ib[1, r47.IB_KIND], ib[1, r47.IB_SIDE] = r47.IBK_CANCEL_STALE, L.SIDE_SELL
    ib[2, r47.IB_KIND] = 99
    ib[3, r47.IB_KIND], ib[3, r47.IB_SIDE], ib[3, r47.IB_PRICE], ib[3, r47.IB_QTY] = r47.IBK_NEW, 0, 100_000, 1
    args[CTL][risk.K_TRADING_ENABLED] = 0
    interpreted.kernel.emit_intents_traced(
        4, ib, args[BOOKS], args[ST], args[G], args[CF], args[CTL], args[RK], args[CMDS], args[CMD_CUR],
        args[CMD_MASK], 0, WALL0, MONO0, 5, 6, 7, 8, True,
    )  # fmt: skip
    rows = command_rows(args)
    assert int(args[CMD_CUR][ring.HEAD]) - int(args[CMD_CUR][ring.TAIL]) == args[CMD_MASK] + 1
    assert int(rows[-1][L.CMD_KIND]) == L.OP_CANCEL_SIDE and rows[-1][L.CMD_SIDE] == L.SIDE_BUY
    assert (rows[-1][L.CMD_CB_TSC], rows[-1][L.CMD_R47_T0], rows[-1][L.CMD_R47_T1]) == (6, 7, 8)
    assert args[G][r47.G_FAULT] == 2 and args[G][r47.G_INTENT_SEQ] == 0


def decision_ring(capacity):
    return np.zeros((capacity, L.DECISION_WIDTH), np.int64), np.zeros(ring.CURSOR_WORDS, np.int64), capacity - 1


def test_decision_capture_records_every_intent_row_and_a_terminator_per_stats_event(engine, interpreted):
    args = fresh(engine)
    slots, cursors, mask = decision_ring(16)
    second = quote_event(1)
    second[L.EV_SOURCE_SEQ], second[L.EV_EXCH_TS] = 42, 2
    push_event(args, quote_event(1))
    push_event(args, second)
    assert interpreted.kernel.drain(*args, 8, 1 << 30, slots, cursors, mask) == 2
    commands = command_rows(args)
    assert [int(r[L.CMD_KIND]) for r in commands] == [L.OP_NEW, L.OP_NEW]
    bid, ask = int(commands[0][L.CMD_PRICE]), int(commands[1][L.CMD_PRICE])
    rows = slots[: int(cursors[ring.HEAD])].tolist()
    assert rows == [
        [41, 0, r47.IBK_NEW, L.SIDE_BUY, bid, 1],
        [41, 0, r47.IBK_NEW, L.SIDE_SELL, ask, 1],
        [41, 0, 0, 0, 0, 0],
        [42, 0, 0, 0, 0, 0],
    ]


def test_a_full_decision_ring_latches_the_fault_and_disarms_new_orders_but_not_cancels(engine, interpreted):
    args = fresh(engine)
    slots, cursors, mask = decision_ring(2)
    push_event(args, quote_event(1))
    interpreted.kernel.drain(*args, 8, 1 << 30, slots, cursors, mask)
    assert args[G][r47.G_FAULT] == 1 and args[CTL][risk.K_TRADING_ENABLED] == 0
    assert cursors[ring.HEAD] == 0
    assert command_rows(args) == []
    args[ST][0, r47.ST_TRK_B] = 1
    args[CTL][risk.K_FAULT_ACK] = args[G][r47.G_FAULT]
    push_event(args, quote_event(2, MID0 + 4 * TICK))
    interpreted.kernel.drain(*args, 8, 1 << 30, slots, cursors, mask)
    kinds = [int(r[L.CMD_KIND]) for r in command_rows(args)]
    assert kinds == [L.OP_CANCEL_SIDE_STALE]
    assert args[G][r47.G_FAULT] == 2 and args[G][r47.G_INTENT_SEQ] == 0


def run_hot_loop_in_thread(args, lat, svc, inject_feedback):
    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(int(kernel.hot_loop(*args, lat, svc, 7))))
    thread.start()
    deadline = time.monotonic() + 10
    while args[EV_CUR][ring.TAIL] < args[EV_CUR][ring.HEAD] and time.monotonic() < deadline:
        time.sleep(0.001)
    inject_feedback(args)
    while args[FB_CUR][ring.TAIL] < args[FB_CUR][ring.HEAD] and time.monotonic() < deadline:
        time.sleep(0.001)
    args[CTL][risk.K_STOP] = 1
    thread.join(10)
    assert not thread.is_alive()
    return outcome[0]


def test_hot_loop_drains_in_batches_applies_idle_feedback_and_stamps_latency_like_the_compiled_loop(
    engine, interpreted, monkeypatch
):
    compiled, python = fresh(engine), fresh(engine)
    for args in (compiled, python):
        args[CTL][risk.K_BATCH] = 2
        for seq in (1, 2, 3):
            push_event(args, quote_event(seq, MID0 + seq * 4 * TICK))

    def inject(args):
        push_feedback(args, L.FBK_CTX_POS, 0, v0=5)

    lat_c, svc_c = np.zeros(8, np.int64), np.zeros(8, np.int64)
    total_c = run_hot_loop_in_thread(compiled, lat_c, svc_c, inject)
    lat_p, svc_p = np.zeros(8, np.int64), np.zeros(8, np.int64)
    relaxed = []

    def relax():
        relaxed.append(1)
        if len(relaxed) == 1:
            inject(python)
        else:
            python[CTL][risk.K_STOP] = 1

    monkeypatch.setattr(interpreted.kernel, "cpu_relax", relax)
    total_p = interpreted.kernel.hot_loop(*python, lat_p, svc_p, 7)
    assert total_c == total_p == 3
    assert len(relaxed) == 2
    assert_same(compiled, python)
    assert python[ST][0, r47.ST_CTX_POS] == 5
    assert np.flatnonzero(lat_c).tolist() == np.flatnonzero(lat_p).tolist() == [0, 1, 2]
    assert np.flatnonzero(svc_c).tolist() == np.flatnonzero(svc_p).tolist() == [0, 1, 2]
