"""Money-safety regressions for the compiled order path: HALT word, rk seqlock, quantity, faults, arming.

Each test pins one defect of the kernel as first written: a HALT that wrote
SG_WARM, rk rows read without a seqlock, quantity fixed at one lot, command
rows lost without a trace, an unchecked intent-buffer write, and a trading
word nothing in src could arm.
"""

from __future__ import annotations

import threading

import numpy as np
import pytest
from numba import njit

from hft_platform.hotpath import layout as L
from hft_platform.hotpath import risk as R
from hft_platform.hotpath._intrinsics import load_acquire, store_release
from hft_platform.hotpath.control import (
    arm_trading,
    disarm_trading,
    fault_count,
    reset_fault,
    store_sg_state,
)
from hft_platform.hotpath.kernel import emit_intents
from hft_platform.hotpath.lob import new_books
from hft_platform.hotpath.r47 import (
    CF_WIDTH,
    G_FAULT,
    G_REJECT,
    G_SLOW,
    IB_KIND,
    IB_PRICE,
    IB_QTY,
    IB_ROWS,
    IB_SIDE,
    IB_WIDTH,
    IBK_CANCEL,
    IBK_NEW,
    ST_PEND_B,
    new_state,
    push_ib,
)
from hft_platform.hotpath.ring import HEAD, TAIL, SpscRing
from hft_platform.hotpath.unit08_halt import is_halted, raise_halt
from hft_platform.risk.storm_guard import StormGuard

pytestmark = pytest.mark.timeout(func_only=True)

WALL = 1_800_000_000_000_000_000
MONO = 1_000_000_000_000
PRICE = 1_000
BIG = 10**12


def _open_control(n_symbols: int = 1):
    ctl, rk = R.new_control(n_symbols)
    ctl[R.K_TRADING_ENABLED] = 1
    ctl[R.K_MAX_LOTS] = 10**9
    ctl[R.K_DL_OPEN_OK] = 1
    ctl[R.K_DL_VALID_UNTIL] = 2**62
    ctl[R.K_DL_BOUNDARY] = 2**62
    ctl[R.K_PUBLISH_MONO] = MONO
    ctl[R.K_PUBLISH_MAX_AGE] = 2**62
    for s in range(n_symbols):
        R.rk_write_row(rk, s, BIG, BIG, BIG, 1, 2**62, 2**62)
    return ctl, rk


def _decide(ctl, rk, side=L.SIDE_BUY, price=PRICE, qty=1):
    return tuple(int(x) for x in R.risk_check_new(ctl, rk, 0, side, price, qty, WALL, MONO))


class _Rig:
    """emit_intents over real arrays: one symbol, a command ring of `capacity` slots."""

    def __init__(self, capacity: int = 16) -> None:
        self.ctl, self.rk = _open_control()
        self.books, _ = new_books(1)
        state = new_state(1)
        self.st, self.g, self.ib = state["st"], state["g"], state["ib"]
        self.cf = np.zeros(CF_WIDTH, dtype=np.int64)
        self.cmds = SpscRing(capacity, L.CMD_WIDTH)

    def fill(self, used: int) -> None:
        self.cmds.cursors[TAIL] = 0
        self.cmds.cursors[HEAD] = used

    def drain(self) -> list[np.ndarray]:
        cur = self.cmds.cursors
        rows = [self.cmds.slots[i & self.cmds.mask].copy() for i in range(int(cur[TAIL]), int(cur[HEAD]))]
        cur[TAIL] = cur[HEAD]
        return rows

    def emit(self, *rows: tuple[int, int, int, int]) -> list[np.ndarray]:
        for k, (kind, side, price, qty) in enumerate(rows):
            self.ib[k, IB_KIND], self.ib[k, IB_SIDE], self.ib[k, IB_PRICE], self.ib[k, IB_QTY] = kind, side, price, qty
        before = int(self.cmds.cursors[HEAD])
        emit_intents(
            len(rows),
            self.ib,
            self.books,
            self.st,
            self.g,
            self.cf,
            self.ctl,
            self.rk,
            self.cmds.slots,
            self.cmds.cursors,
            self.cmds.mask,
            0,
            WALL,
            MONO,
            0,
        )
        head = int(self.cmds.cursors[HEAD])
        return [self.cmds.slots[i & self.cmds.mask].copy() for i in range(before, head)]


def test_raise_halt_blocks_new_orders_on_the_risk_control_word():
    ctl, rk = _open_control()
    assert _decide(ctl, rk)[0] == R.R_OK
    raise_halt(ctl)
    assert int(ctl[R.K_SG_STATE]) == R.SG_HALT
    assert _decide(ctl, rk)[0] == R.R_STORM_HALT
    assert is_halted(ctl)


@pytest.mark.parametrize("state", [R.SG_NORMAL, R.SG_WARM, R.SG_STORM, R.SG_HALT, 7])
def test_raise_halt_never_lowers_the_state_word(state):
    ctl, _ = _open_control()
    ctl[R.K_SG_STATE] = state
    raise_halt(ctl)
    assert int(ctl[R.K_SG_STATE]) == max(state, R.SG_HALT)
    assert is_halted(ctl)


def test_is_halted_reads_out_of_range_state_as_halt():
    ctl, rk = _open_control()
    ctl[R.K_SG_STATE] = -1
    assert is_halted(ctl)
    assert _decide(ctl, rk)[0] == R.R_STORM_HALT


def test_stormguard_trigger_halt_reaches_kernel_word_before_it_returns():
    ctl, rk = _open_control()
    guard = StormGuard()
    guard.set_state_sink(lambda state: store_sg_state(ctl, state))
    assert int(ctl[R.K_SG_STATE]) == R.SG_NORMAL
    guard.trigger_halt("test")
    assert int(ctl[R.K_SG_STATE]) == R.SG_HALT
    assert _decide(ctl, rk)[0] == R.R_STORM_HALT


def test_stormguard_state_sink_receives_current_state_on_install_and_each_transition():
    seen: list[int] = []
    guard = StormGuard()
    guard.trigger_storm("test")
    guard.set_state_sink(seen.append)
    guard.trigger_halt("test")
    assert seen == [R.SG_STORM, R.SG_HALT]


def test_risk_row_mid_write_rejects_new_after_bounded_retries():
    ctl, rk = _open_control()
    ver = int(rk[0, R.RK_VER])
    rk[0, R.RK_VER] = ver + 1
    assert _decide(ctl, rk) == (R.R_TORN_ROW, 0, 0)
    rk[0, R.RK_VER] = ver + 2
    assert _decide(ctl, rk)[0] == R.R_OK


def test_rk_write_row_publishes_even_version_and_leaves_net_to_the_kernel():
    _, rk = R.new_control(1)
    rk[0, R.RK_NET] = 5
    R.rk_write_row(rk, 0, 11, 12, 13, 14, 15, 16)
    R.rk_write_row(rk, 0, 21, 22, 23, 24, 25, 26)
    assert int(rk[0, R.RK_VER]) == 4
    assert [int(x) for x in rk[0, R.RK_VALID : R.RK_NET + 1]] == [1, 21, 22, 23, 24, 25, 26, 5]


@njit(nogil=True)
def _rewrite_rows(rk, stop):
    flips = 0
    while load_acquire(stop, 0) == 0:
        if flips & 1:
            R.rk_write_row(rk, 0, 100, BIG, BIG, 1, 2**62, 2**62)
        else:
            R.rk_write_row(rk, 0, BIG, 100, BIG, 1, 2**62, 2**62)
        flips += 1
    return flips


@njit(nogil=True)
def _decide_many(ctl, rk, n, counts, stop):
    for _ in range(n):
        code = R.risk_check_new(ctl, rk, 0, L.SIDE_BUY, PRICE, 1, WALL, MONO)[0]
        counts[code] += 1
    store_release(stop, 0, 1)


def test_risk_check_never_decides_on_a_torn_row_under_concurrent_rewrites(compiled_kernels):
    """Every consistent row rejects (price cap, or max notional); only a mix of the two would approve."""
    ctl, rk = _open_control()
    counts = np.zeros(64, dtype=np.int64)
    stop = np.zeros(1, dtype=np.int64)
    _decide_many(ctl, rk, 1, np.zeros(64, dtype=np.int64), np.zeros(1, dtype=np.int64))
    _rewrite_rows(rk, np.ones(1, dtype=np.int64))
    flips = [0]
    # The fixture starts with a legal row. A reader which beats the
    # writer to the CPU can legitimately approve on that initial row.
    assert _decide(ctl, rk)[0] == R.R_OK
    ready = threading.Event()

    def publish_and_rewrite():
        R.rk_write_row(rk, 0, 100, BIG, BIG, 1, 2**62, 2**62)
        ready.set()
        flips[0] = _rewrite_rows(rk, stop)

    writer = threading.Thread(target=publish_and_rewrite)
    writer.start()
    try:
        assert ready.wait(5), "writer failed to publish its first rejecting row"
        _decide_many(ctl, rk, 3_000_000, counts, stop)
    finally:
        stop[0] = 1
        writer.join(10)
    assert not writer.is_alive()
    assert flips[0] > 1000, "the writer never overlapped the reader"
    assert counts[R.R_OK] == 0, f"approved on a torn row: {dict(enumerate(counts[counts > 0]))}"
    assert counts[R.R_PRICE_CAP] > 0 and counts[R.R_MAX_NOTIONAL] > 0
    allowed = {R.R_PRICE_CAP, R.R_MAX_NOTIONAL, R.R_TORN_ROW}
    assert set(np.flatnonzero(counts).tolist()) <= allowed


def test_emit_intents_prices_and_writes_the_intent_quantity():
    rig = _Rig()
    R.rk_write_row(rig.rk, 0, BIG, 2_500, BIG, 1, 2**62, 2**62)
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 2))
    assert (int(row[L.CMD_KIND]), int(row[L.CMD_QTY])) == (L.OP_NEW, 2)
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 3))
    assert int(row[L.CMD_KIND]) == L.OP_REJECT
    assert (int(row[L.CMD_REASON]), int(row[L.CMD_AUX0]), int(row[L.CMD_AUX1])) == (R.R_MAX_NOTIONAL, 3_000, 2_500)
    assert int(row[L.CMD_QTY]) == 3


def test_emit_intents_checks_position_limit_with_the_intent_quantity():
    rig = _Rig()
    rig.ctl[R.K_MAX_LOTS] = 2
    (row,) = rig.emit((IBK_NEW, L.SIDE_SELL, PRICE, 3))
    assert int(row[L.CMD_KIND]) == L.OP_REJECT
    assert (int(row[L.CMD_REASON]), int(row[L.CMD_AUX0])) == (R.R_POSITION_LIMIT, -3)


def test_stale_control_reject_carries_the_intent_quantity():
    rig = _Rig()
    rig.ctl[R.K_PUBLISH_MAX_AGE] = -1
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 4))
    assert (int(row[L.CMD_KIND]), int(row[L.CMD_REASON]), int(row[L.CMD_QTY])) == (
        L.OP_REJECT,
        R.R_STALE_CONTROL,
        4,
    )


def test_lost_slow_intent_latches_fault_that_disables_new_until_reset():
    rig = _Rig(capacity=4)
    rig.ctl[R.K_PUBLISH_MAX_AGE] = -1
    rig.st[0, ST_PEND_B] = 1
    rig.fill(4)
    assert rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1)) == []
    assert fault_count(rig.g) >= 1
    assert rig.st[0, ST_PEND_B] == 0
    rig.drain()
    rig.ctl[R.K_PUBLISH_MAX_AGE] = 2**62
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1))
    assert (int(row[L.CMD_KIND]), int(row[L.CMD_REASON])) == (L.OP_REJECT, R.R_FAULTED)
    (row,) = rig.emit((IBK_CANCEL, L.SIDE_BUY, 0, 0))
    assert int(row[L.CMD_KIND]) == L.OP_CANCEL_SIDE
    assert reset_fault(rig.ctl, rig.g) == fault_count(rig.g)
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1))
    assert int(row[L.CMD_KIND]) == L.OP_NEW


def test_lost_reject_latches_fault():
    rig = _Rig(capacity=4)
    rig.ctl[R.K_TRADING_ENABLED] = 0
    rig.fill(4)
    assert rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1)) == []
    assert int(rig.g[G_REJECT]) == 1
    assert fault_count(rig.g) == 2
    rig.drain()
    rig.ctl[R.K_TRADING_ENABLED] = 1
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1))
    assert int(row[L.CMD_REASON]) == R.R_FAULTED


def test_command_space_precheck_latches_fault_before_any_row_is_written():
    rig = _Rig(capacity=4)
    rig.fill(3)
    rows = rig.emit((IBK_CANCEL, L.SIDE_SELL, 0, 0), (IBK_NEW, L.SIDE_BUY, PRICE, 1))
    assert [int(r[L.CMD_KIND]) for r in rows] == [L.OP_CANCEL_SIDE]
    assert int(rig.g[G_SLOW]) == 0
    assert fault_count(rig.g) == 2


def test_fault_latched_after_an_acknowledgement_keeps_new_disabled():
    rig = _Rig(capacity=4)
    rig.fill(4)
    rig.emit((IBK_CANCEL, L.SIDE_BUY, 0, 0))
    reset_fault(rig.ctl, rig.g)
    rig.emit((IBK_CANCEL, L.SIDE_BUY, 0, 0))
    rig.drain()
    (row,) = rig.emit((IBK_NEW, L.SIDE_BUY, PRICE, 1))
    assert int(row[L.CMD_REASON]) == R.R_FAULTED


def test_healthy_ring_never_latches_a_fault():
    rig = _Rig()
    rows = rig.emit((IBK_CANCEL, L.SIDE_BUY, 0, 0), (IBK_NEW, L.SIDE_BUY, PRICE, 1), (IBK_NEW, L.SIDE_SELL, PRICE, 1))
    assert [int(r[L.CMD_KIND]) for r in rows] == [L.OP_CANCEL_SIDE, L.OP_NEW, L.OP_NEW]
    assert fault_count(rig.g) == 0


@pytest.mark.parametrize("n", [IB_ROWS, IB_ROWS + 3, -1])
def test_push_ib_past_the_buffer_latches_fault_without_writing(n):
    backing = np.zeros((IB_ROWS + 4, IB_WIDTH), dtype=np.int64)
    ib = backing[:IB_ROWS]
    g = new_state(1)["g"]
    assert push_ib(ib, g, n, IBK_NEW, L.SIDE_BUY, PRICE, 1) == n
    assert int(g[G_FAULT]) == 1
    assert not backing.any()


def test_push_ib_within_the_buffer_writes_every_column():
    ib = np.zeros((IB_ROWS, IB_WIDTH), dtype=np.int64)
    g = new_state(1)["g"]
    assert push_ib(ib, g, IB_ROWS - 1, IBK_NEW, L.SIDE_SELL, PRICE, 3) == IB_ROWS
    assert [int(x) for x in ib[IB_ROWS - 1]] == [IBK_NEW, L.SIDE_SELL, PRICE, 3]
    assert int(g[G_FAULT]) == 0


@pytest.mark.parametrize(
    "reconciled, ledger_enforce, fresh_publish",
    [
        (False, True, True),
        (True, False, True),
        (True, True, False),
        (False, False, False),
        (1, True, True),
        (True, "yes", True),
        (True, True, None),
    ],
)
def test_arm_trading_refuses_and_disarms_without_every_precondition(reconciled, ledger_enforce, fresh_publish):
    ctl, rk = _open_control()
    assert arm_trading(ctl, reconciled=reconciled, ledger_enforce=ledger_enforce, fresh_publish=fresh_publish) is False
    assert int(ctl[R.K_TRADING_ENABLED]) == 0
    assert _decide(ctl, rk)[0] == R.R_DISABLED


def test_arm_trading_arms_only_with_every_precondition_true():
    ctl, rk = _open_control()
    disarm_trading(ctl)
    assert _decide(ctl, rk)[0] == R.R_DISABLED
    assert arm_trading(ctl, reconciled=True, ledger_enforce=True, fresh_publish=True) is True
    assert int(ctl[R.K_TRADING_ENABLED]) == 1
    assert _decide(ctl, rk)[0] == R.R_OK


def test_new_engine_control_block_starts_disarmed():
    ctl, _ = R.new_control(1)
    assert int(ctl[R.K_TRADING_ENABLED]) == 0
