"""Differential checks for the compiled kernels and a separately loaded Python copy."""

from __future__ import annotations

import importlib
import sys
import types

import numba
import numpy as np
import pytest

import hft_platform.hotpath as package
from hft_platform.hotpath import kernel, lob, r47, ring, risk
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.engine import HotPathEngine
from tests.unit.hotpath._r47_lockstep import open_risk

pytestmark = pytest.mark.timeout(func_only=True)


def _load_interpreted():
    """Load dependencies together, then restore every import and JIT setting."""
    names = ("lob", "r47", "risk", "ring", "kernel")
    qualified = [f"hft_platform.hotpath.{name}" for name in names]
    originals = {name: sys.modules.get(name) for name in qualified}
    attributes = {name: getattr(package, name, None) for name in names}
    old_jit = numba.config.DISABLE_JIT
    loaded = {}
    try:
        numba.config.DISABLE_JIT = 1
        for name in qualified:
            sys.modules.pop(name, None)
        for short, name in zip(names, qualified, strict=True):
            loaded[short] = importlib.import_module(name)
        for module in (loaded["ring"], loaded["risk"], loaded["kernel"]):
            module.load_acquire = lambda a, i: a[i]
            module.store_release = lambda a, i, value: a.__setitem__(i, value)
            module.rdtsc = lambda: 1
            module.cpu_relax = lambda: None
            module.fence_acquire = lambda: None
            module.fence_release = lambda: None
            module.prefetch = lambda a, i, write: None
    finally:
        numba.config.DISABLE_JIT = old_jit
        for short, name in zip(names, qualified, strict=True):
            if originals[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = originals[name]
            setattr(package, short, attributes[short])
    return types.SimpleNamespace(**loaded)


@pytest.fixture(scope="module")
def interpreted(compiled_kernels):
    previous_jit = numba.config.DISABLE_JIT
    modules = _load_interpreted()
    assert numba.config.DISABLE_JIT == previous_jit
    return modules


@pytest.fixture(scope="module")
def prepared(interpreted):
    """Warm the omitted-default Numba drain specialization outside the test timeout."""
    engine = HotPathEngine(
        ["TMFL6"],
        [10_000],
        {
            "spread_threshold_pts": 5,
            "max_pos": 10,
            "quote_cooldown_ms": 0,
            "queue_cancel_threshold": 1.0,
            "pe_danger_threshold": 0.0,
            "toxicity_max": 9999,
        },
        manual_clock=True,
        event_capacity=16,
        command_capacity=16,
        feedback_capacity=16,
    )
    kernel.drain(*engine._args(), 0)
    open_risk(engine)
    engine.set_clock(1_800_000_000_000_000_000, 1_000_000_000_000)
    books, imb = lob.new_books(1)
    lob.lob_apply_one(books, imb, np.zeros(L.EVENT_WIDTH, np.int64))
    cursors = np.zeros(ring.CURSOR_WORDS, np.int64)
    slots = np.zeros((2, L.EVENT_WIDTH), np.int64)
    ring.ring_claim(cursors, 1)
    ring.ring_commit(slots, cursors, 1, 0)
    ring.ring_published(cursors)
    ring.ring_release(cursors, 1)
    ring.ring_publish(cursors, 1)
    risk.risk_check_new(
        engine.ctl, engine.rk, 0, 0, 100_000, 1, engine.ctl[risk.K_NOW_WALL], engine.ctl[risk.K_NOW_MONO]
    )
    args = engine._args()
    kernel.emit_intents(
        0,
        args[19],
        args[6],
        args[8],
        args[14],
        args[15],
        args[17],
        args[18],
        args[20],
        args[21],
        args[22],
        0,
        args[17][risk.K_NOW_WALL],
        args[17][risk.K_NOW_MONO],
        0,
    )
    return engine


def _copies(args):
    return tuple(x.copy() if isinstance(x, np.ndarray) else x for x in args)


def _equal_args(left, right, *, command_index=None):
    for index, (a, b) in enumerate(zip(left, right, strict=True)):
        if isinstance(a, np.ndarray):
            if index == command_index:
                a, b = a.copy(), b.copy()
                a[:, L.CMD_DONE_TSC] = b[:, L.CMD_DONE_TSC] = 0
                a[:, L.CMD_T0_TSC] = b[:, L.CMD_T0_TSC] = 0
                a[:, L.CMD_R47_T0] = b[:, L.CMD_R47_T0] = 0
                a[:, L.CMD_R47_T1] = b[:, L.CMD_R47_T1] = 0
            np.testing.assert_array_equal(a, b)
        else:
            assert a == b


def _event(kind, timestamp, bid=0, ask=0, bqty=0, aqty=0):
    ev = np.zeros(L.EVENT_WIDTH, np.int64)
    ev[L.EV_KIND] = kind
    ev[L.EV_EXCH_TS] = timestamp
    if kind == L.KIND_BIDASK:
        ev[L.EV_N_BID] = int(bid > 0)
        ev[L.EV_N_ASK] = int(ask > 0)
        ev[L.EV_BID_PX], ev[L.EV_ASK_PX] = bid, ask
        ev[L.EV_BID_QTY], ev[L.EV_ASK_QTY] = bqty, aqty
    else:
        ev[L.EV_LAST_PX], ev[L.EV_LAST_QTY] = bid, bqty
    return ev


def test_interpreted_book_updates_match_compiled(prepared, interpreted):
    compiled = lob.new_books(1)
    python = lob.new_books(1)
    events = [
        _event(L.KIND_BIDASK, 10, 100_000, 160_000, 7, 3),
        _event(L.KIND_BIDASK, 9, 80_000, 90_000, 1, 1),
        _event(L.KIND_TICK, 11, 130_000, bqty=2),
        _event(L.KIND_TICK, 10, 120_000, bqty=9),
        _event(L.KIND_BIDASK, 0, 100_000, 100_000),
        _event(L.KIND_BIDASK, 12, 180_000, 170_000, 1, 5),
        _event(L.KIND_BIDASK, 13, 100_000, 0, 1),
        _event(L.KIND_BIDASK, 14),
    ]
    deep = _event(L.KIND_BIDASK, 15)
    deep[L.EV_N_BID], deep[L.EV_N_ASK] = 5, 4
    deep[L.EV_BID_PX : L.EV_BID_PX + 5] = [100_000, 90_000, 80_000, 70_000, 60_000]
    deep[L.EV_ASK_PX : L.EV_ASK_PX + 4] = [110_000, 120_000, 130_000, 140_000]
    deep[L.EV_BID_QTY : L.EV_BID_QTY + 5] = [1, 2, 3, 4, 5]
    deep[L.EV_ASK_QTY : L.EV_ASK_QTY + 4] = [6, 7, 8, 9]
    events.append(deep)
    for ev in events:
        assert lob.lob_apply_one(*compiled, ev) == interpreted.lob.lob_apply_one(*python, ev)
        _equal_args(compiled, python)


def test_interpreted_ring_operations_match_compiled(prepared, interpreted):
    states = [(np.zeros((2, L.EVENT_WIDTH), np.int64), np.zeros(ring.CURSOR_WORDS, np.int64)) for _ in range(2)]
    for i in range(4):
        for module, (slots, cursors) in zip((ring, interpreted.ring), states, strict=True):
            head = module.ring_claim(cursors, 1)
            assert head == i
            slots[head & 1, L.EV_BID_PX] = 10 + i
            module.ring_commit(slots, cursors, 1, head)
            assert module.ring_published(cursors) == i + 1
        assert ring.ring_claim(states[0][1], 1) == interpreted.ring.ring_claim(states[1][1], 1)
        if i % 2 == 1:
            assert ring.ring_claim(states[0][1], 1) == -1
            for module, (_, cursors) in zip((ring, interpreted.ring), states, strict=True):
                module.ring_release(cursors, i + 1)
        a, b = states[0][0].copy(), states[1][0].copy()
        assert np.all(a[: min(i + 1, 2), L.EV_INGEST_TSC] > 0)
        assert np.all(b[: min(i + 1, 2), L.EV_INGEST_TSC] > 0)
        a[:, L.EV_INGEST_TSC] = b[:, L.EV_INGEST_TSC] = 0
        np.testing.assert_array_equal(a, b)
        np.testing.assert_array_equal(states[0][1], states[1][1])
    ring.ring_publish(states[0][1], 4)
    interpreted.ring.ring_publish(states[1][1], 4)
    np.testing.assert_array_equal(states[0][1], states[1][1])


@pytest.mark.parametrize(
    "scenario, expected",
    [
        ("ok", risk.R_OK),
        ("disabled", risk.R_DISABLED),
        ("stale", risk.S_STALE_CONTROL),
        ("unresolved", risk.S_UNRESOLVED),
        ("halt", risk.R_STORM_HALT),
        ("storm", risk.R_STORM_BLOCKED),
        ("backpressure", risk.R_BACKPRESSURE),
        ("exempt", risk.S_EXEMPT),
        ("price", risk.R_PRICE_ZERO),
        ("qty", risk.R_QTY_ZERO),
        ("cap", risk.R_PRICE_CAP),
        ("notional", risk.R_MAX_NOTIONAL),
        ("symbol_notional", risk.R_PER_SYMBOL_NOTIONAL),
        ("overflow", risk.S_OVERFLOW),
        ("position", risk.R_POSITION_LIMIT),
        ("daily", risk.S_DAILY_LOSS),
        ("expiry", risk.R_EXPIRY),
        ("reduce", risk.S_REDUCE_BYPASS),
    ],
)
def test_interpreted_risk_decisions_match_compiled(prepared, interpreted, scenario, expected):
    ctl, rk = prepared.ctl.copy(), prepared.rk.copy()
    wall, mono = int(ctl[risk.K_NOW_WALL]), int(ctl[risk.K_NOW_MONO])
    price, qty = 100_000, 1
    if scenario == "disabled":
        ctl[risk.K_TRADING_ENABLED] = 0
    if scenario == "stale":
        ctl[risk.K_PUBLISH_MAX_AGE] = 0
    if scenario == "unresolved":
        rk[0, risk.RK_VALID] = 0
    if scenario in ("halt", "exempt"):
        ctl[risk.K_SG_STATE] = risk.SG_HALT
    if scenario == "exempt":
        ctl[risk.K_HALT_EXEMPT] = 1
    if scenario == "storm":
        ctl[risk.K_SG_STATE] = risk.SG_STORM
    if scenario == "backpressure":
        ctl[risk.K_BP_THR_US], ctl[risk.K_BP_START_MONO] = 1, mono - 1000
    if scenario == "price":
        price = 0
    if scenario == "qty":
        qty = 0
    if scenario == "cap":
        rk[0, risk.RK_PRICE_CAP] = 1
    if scenario == "notional":
        rk[0, risk.RK_MAX_NOTIONAL] = 1
    if scenario == "symbol_notional":
        rk[0, risk.RK_PER_SYM_NOTIONAL] = 1
    if scenario == "overflow":
        rk[0, risk.RK_PRICE_CAP] = risk.INT64_MAX
        price, qty = risk.INT64_MAX // int(rk[0, risk.RK_MULT]), 2
    if scenario == "position":
        ctl[risk.K_MAX_LOTS] = 0
    if scenario == "daily":
        ctl[risk.K_DL_OPEN_OK] = 0
    if scenario == "expiry":
        ctl[risk.K_EXPIRY_ENABLED] = 1
        rk[0, risk.RK_EXP_START], rk[0, risk.RK_EXP_END] = wall - 1, wall + 1
    if scenario == "reduce":
        rk[0, risk.RK_NET] = -1
        rk[0, risk.RK_PRICE_CAP] = 1
    a, b = (ctl.copy(), rk.copy()), (ctl.copy(), rk.copy())
    result = risk.risk_check_new(*a, 0, 0, price, qty, wall, mono)
    assert result == interpreted.risk.risk_check_new(*b, 0, 0, price, qty, wall, mono)
    assert result[0] == expected
    _equal_args(a, b)


@pytest.mark.parametrize("scenario", ["approved", "rejected", "slow", "full", "stale"])
def test_interpreted_kernel_drains_match_compiled(prepared, interpreted, scenario):
    a = _copies(prepared._args())
    b = _copies(prepared._args())
    for args in (a, b):
        events, event_cur, _, feedback, feedback_cur = args[:5]
        ctl, rk = args[17], args[18]
        if scenario == "rejected":
            ctl[risk.K_TRADING_ENABLED] = 0
        if scenario == "slow":
            rk[0, risk.RK_VALID] = 0
        if scenario == "full":
            args[21][ring.HEAD] = 10
        if scenario == "stale":
            args[15][r47.CF_STALE_EVENT_NS] = 1
        feedback[1, L.FB_KIND] = L.FBK_CTX_POS
        feedback[1, L.FB_V0] = 1
        feedback[2, L.FB_KIND] = L.FBK_TRACKED
        feedback[2, L.FB_V0] = 1
        feedback[3, L.FB_KIND] = L.FBK_NET_POS
        feedback[3, L.FB_V0] = 1
        feedback_cur[ring.HEAD] = 4
        events[0] = _event(L.KIND_BIDASK, 10, 200_000_000, 200_060_000, 9, 3)
        events[1] = _event(L.KIND_TICK, 11, 200_060_000, bqty=4)
        events[2] = _event(L.KIND_BIDASK, 12, 200_010_000, 200_070_000, 3, 9)
        events[3] = _event(L.KIND_BIDASK, 13, 200_010_000, 0, 2)
        if scenario == "stale":
            events[:4, L.EV_LOCAL_TS] = 1
        event_cur[ring.HEAD] = 4
    assert kernel.drain(*a, 2) == interpreted.kernel.drain(*b, 2)
    _equal_args(a, b, command_index=20)
    assert kernel.drain(*a, 20) == interpreted.kernel.drain(*b, 20)
    _equal_args(a, b, command_index=20)
    if scenario == "approved":
        assert a[21][ring.HEAD] > 0 and L.OP_NEW in a[20][:, L.CMD_KIND]
    if scenario == "rejected":
        assert a[14][r47.G_REJECT] > 0
    if scenario == "slow":
        assert a[14][r47.G_SLOW] == 0, "an unresolved row is rejected in the kernel, never handed to Python"
        assert a[14][r47.G_REJECT] > 0
    if scenario == "full":
        assert a[14][r47.G_CMD_FULL] > 0
    if scenario == "stale":
        assert a[14][r47.G_STALE_SKIP] > 0


def test_interpreted_r47_warmup_and_feedback_match_compiled(prepared, interpreted):
    a, b = _copies(prepared._args()), _copies(prepared._args())
    for args in (a, b):
        args[15][r47.CF_SPREAD_THR] = 1_000_000
    for batch in range(42):
        for args in (a, b):
            events, cursors = args[0], args[1]
            cursors[ring.HEAD] = cursors[ring.TAIL] = 0
            for i in range(8):
                step = batch * 8 + i
                if step % 3 == 0:
                    events[i] = _event(L.KIND_BIDASK, step + 1, 200_000_000, 200_060_000, 1 + step % 9, 9 - step % 9)
                else:
                    events[i] = _event(
                        L.KIND_TICK, step + 1, 200_060_000 if step % 2 else 200_000_000, bqty=1 + step % 4
                    )
            cursors[ring.HEAD] = 8
        assert kernel.drain(*a, 8) == interpreted.kernel.drain(*b, 8)
        _equal_args(a, b, command_index=20)
    assert a[8][0, r47.ST_PE_WARM] == 1
    assert a[8][0, r47.ST_PE_DQLEN] == r47.PE_WINDOW
    assert a[8][0, r47.ST_MFG_WARM] == 1
    for kind, side, qty, remaining, flags, value in [
        (L.FBK_FILL, 0, 2, 0, 0, 0),
        (L.FBK_FILL, 1, 1, 0, 0, 0),
        (L.FBK_TERMINAL, 0, 0, 2, 0, 0),
        (L.FBK_TERMINAL, 1, 0, 2, L.FBF_SKIP_DECREMENT, 0),
        (L.FBK_RISK_FEEDBACK, 1, 0, 0, 0, 0),
        (L.FBK_RISK_FEEDBACK, 0, 0, 0, L.FBF_WAS_APPROVED, 0),
        (L.FBK_FEATURE_FLAGS, 0, 0, 0, 0, L.QUALITY_STATE_RESET),
        (L.FBK_GAP, 0, 0, 0, 0, 0),
    ]:
        for args in (a, b):
            fb, cur = args[3], args[4]
            cur[ring.HEAD] = cur[ring.TAIL] = 0
            fb[0] = 0
            fb[0, L.FB_KIND], fb[0, L.FB_SIDE] = kind, side
            fb[0, L.FB_QTY], fb[0, L.FB_REMAINING] = qty, remaining
            fb[0, L.FB_FLAGS], fb[0, L.FB_V0] = flags, value
            cur[ring.HEAD] = 1
        assert kernel.drain(*a, 0) == interpreted.kernel.drain(*b, 0)
        _equal_args(a, b, command_index=20)


def test_interpreted_import_restores_compiled_modules(prepared, interpreted):
    for name in ("lob", "r47", "risk", "ring", "kernel"):
        compiled = globals()[name]
        assert sys.modules[f"hft_platform.hotpath.{name}"] is compiled
        assert getattr(package, name) is compiled
        assert getattr(interpreted, name) is not compiled
    assert hasattr(kernel.drain, "py_func")
    assert not hasattr(interpreted.kernel.drain, "py_func")


def test_interpreted_import_failure_restores_modules_and_jit(prepared, monkeypatch):
    previous_jit = numba.config.DISABLE_JIT
    original_import = importlib.import_module

    def fail_second_import(name):
        if name == "hft_platform.hotpath.r47":
            raise RuntimeError("injected import failure")
        return original_import(name)

    monkeypatch.setattr(importlib, "import_module", fail_second_import)
    with pytest.raises(RuntimeError, match="injected import failure"):
        _load_interpreted()
    assert numba.config.DISABLE_JIT == previous_jit
    for name in ("lob", "r47", "risk", "ring", "kernel"):
        assert sys.modules[f"hft_platform.hotpath.{name}"] is globals()[name]
        assert getattr(package, name) is globals()[name]


@pytest.mark.parametrize("scenario", ["approved", "rejected", "slow"])
def test_interpreted_emit_intents_full_ring_match_compiled(prepared, interpreted, scenario):
    a, b = _copies(prepared._args()), _copies(prepared._args())
    for args in (a, b):
        args[21][ring.HEAD] = args[22] + 1
        args[19][0, r47.IB_KIND] = r47.IBK_NEW
        args[19][0, r47.IB_SIDE] = L.SIDE_BUY
        args[19][0, r47.IB_PRICE] = 100_000
        args[19][0, r47.IB_QTY] = 1
        args[8][0, r47.ST_PEND_B] = 1
        if scenario == "rejected":
            args[17][risk.K_TRADING_ENABLED] = 0
        if scenario == "slow":
            args[18][0, risk.RK_VALID] = 0

    def call(module, args):
        ctl = args[17]
        return module.emit_intents(
            1,
            args[19],
            args[6],
            args[8],
            args[14],
            args[15],
            ctl,
            args[18],
            args[20],
            args[21],
            args[22],
            0,
            ctl[risk.K_NOW_WALL],
            ctl[risk.K_NOW_MONO],
            0,
        )

    assert call(kernel, a) == call(interpreted.kernel, b)
    _equal_args(a, b, command_index=20)
    assert a[14][r47.G_CMD_FULL] > 0
    assert a[8][0, r47.ST_PEND_B] == 0
    assert a[14][r47.G_FAULT] == 2, "a full ring latches the fault at the pre-check and again at the lost reject"
    assert a[14][r47.G_REJECT] == 1
    assert a[14][r47.G_SLOW] == 0, "a latched fault rejects the NEW before risk could hand it to the slow path"


def test_interpreted_hot_loop_stopped_matches_compiled(prepared, interpreted):
    a, b = _copies(prepared._args()), _copies(prepared._args())
    a[17][risk.K_STOP] = b[17][risk.K_STOP] = 1
    lat_a, lat_b = np.zeros(2, np.int64), np.zeros(2, np.int64)
    svc_a, svc_b = np.zeros(2, np.int64), np.zeros(2, np.int64)
    assert kernel.hot_loop(*a, lat_a, svc_a, -1) == interpreted.kernel.hot_loop(*b, lat_b, svc_b, -1) == 0
    _equal_args(a, b, command_index=20)
    np.testing.assert_array_equal(lat_a, lat_b)
    np.testing.assert_array_equal(svc_a, svc_b)
