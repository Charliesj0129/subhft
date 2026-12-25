"""The risk kernel bodies run as plain Python, agree with the compiled kernel and hold their documented verdicts."""

from __future__ import annotations

import numpy as np
import pytest

from hft_platform.hotpath import risk
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

WALL = 1_800_000_000_000_000_000
MONO = 1_000_000_000_000
INT64_MAX = risk.INT64_MAX
INT64_MIN = risk.INT64_MIN
BUY, SELL = 0, 1


@pytest.fixture(scope="module")
def python_risk(compiled_kernels):
    return load_interpreted("risk").risk


def pick(rng, options, benign=None, bias=0.0):
    """Take benign with probability bias, otherwise a uniform choice from options."""
    if benign is not None and rng.random() < bias:
        return benign
    return options[int(rng.integers(0, len(options)))]


def random_state(rng, wall, mono, bias):
    ctl, rk = risk.new_control(2)
    boundary = risk.p5_boundary(wall)
    ctl[risk.K_TRADING_ENABLED] = pick(rng, [0, 1], 1, bias)
    ctl[risk.K_DL_ESCALATE] = pick(rng, [0, 1], 0, bias)
    ctl[risk.K_PUBLISH_MONO] = pick(rng, [mono - 1000, mono + 5, -1, mono - 10**12], mono - 1000, bias)
    ctl[risk.K_PUBLISH_MAX_AGE] = pick(rng, [2**62, 10**9, 0], 2**62, bias)
    ctl[risk.K_SG_STATE] = pick(rng, [0, 1, 2, 3, -1, 4], 0, bias)
    ctl[risk.K_HALT_EXEMPT] = pick(rng, [0, 1])
    ctl[risk.K_BP_THR_US] = pick(rng, [0, 1, 100], 0, bias)
    ctl[risk.K_BP_START_MONO] = pick(rng, [0, mono - 500, mono - 10**9, -5])
    ctl[risk.K_MAX_LOTS] = pick(rng, [0, 1, 2, 5, 10**9], 10**9, bias)
    ctl[risk.K_EXPIRY_ENABLED] = pick(rng, [0, 1], 0, bias)
    ctl[risk.K_DL_OPEN_OK] = pick(rng, [0, 1], 1, bias)
    ctl[risk.K_DL_VALID_UNTIL] = pick(rng, [2**62, wall - 1, wall + 1], 2**62, bias)
    ctl[risk.K_DL_BOUNDARY] = pick(rng, [2**62, boundary - risk.DAY_NS, boundary], 2**62, bias)
    ctl[risk.K_CONFIG_STATE] = pick(rng, [0, 1], 0, bias)
    ctl[risk.K_EXEMPT_SYNC_FAULT] = pick(rng, [0, 1, 2], 0, bias)
    ctl[risk.K_POSITION_CONFLICT] = pick(rng, [0, 1], 0, bias)
    ctl[risk.K_REDUCE_ONLY] = pick(rng, [0, 1], 0, bias)
    ctl[risk.K_CLOSE_ACK] = pick(rng, [0, 5, 6])
    ctl[risk.K_LAST_NEW_CMD] = pick(rng, [0, 5])
    ctl[risk.K_P5_DL_VER] = pick(rng, [0, 2, 4, 3], 2, bias)
    ctl[risk.K_P5_DL_MODE] = pick(rng, [0, 1, 2], 1, bias)
    ctl[risk.K_P5_DL_FLAGS] = int(rng.integers(0, 32))
    ctl[risk.K_P5_DL_TOTAL] = int(rng.integers(-300, 100))
    ctl[risk.K_P5_DL_LAST_TOTAL] = int(rng.integers(-300, 100))
    ctl[risk.K_P5_DL_NEXT_TOTAL] = int(rng.integers(-300, 100))
    ctl[risk.K_P5_DL_LAST_WALL] = wall - pick(rng, [0, 10, 10**6, 10**12, -5])
    ctl[risk.K_P5_DL_LAST_MONO] = mono - pick(rng, [0, 10, 10**6, 10**12, -5])
    ctl[risk.K_P5_DL_GRACE] = pick(rng, [0, 1000, 10**9])
    ctl[risk.K_P5_DL_COOLDOWN_UNTIL] = wall + pick(rng, [-10, 0, 10, 10**9])
    ctl[risk.K_P5_DL_HARD] = pick(rng, [100, 200])
    ctl[risk.K_P5_DL_SOFT] = pick(rng, [50, 100])
    ctl[risk.K_P5_DL_RECOVERY] = pick(rng, [10, 60])
    ctl[risk.K_P5_DL_COOLDOWN_NS] = pick(rng, [0, 10**9])
    ctl[risk.K_P5_DL_BOUNDARY] = boundary + pick(rng, [-risk.DAY_NS, 0, risk.DAY_NS], 0, 0.5)
    ctl[risk.K_P5_DL_ACK] = pick(rng, [0, 1, 2])
    ctl[risk.K_P5_KS_SEQ] = pick(rng, [0, 1, 2])
    ctl[risk.K_P5_KS_FLAGS] = int(rng.integers(0, 32))
    ctl[risk.K_P5_KS_UNTIL] = wall + pick(rng, [-10, 10**9])
    ctl[risk.K_P5_KS_DAY] = boundary + pick(rng, [-risk.DAY_NS, 0, risk.DAY_NS])
    for s in range(2):
        rk[s, risk.RK_VALID] = pick(rng, [0, 1], 1, bias)
        rk[s, risk.RK_PRICE_CAP] = pick(rng, [1000, 10**6, 10**15], 10**15, bias)
        rk[s, risk.RK_MAX_NOTIONAL] = pick(rng, [10**6, 10**9, 10**17], 10**17, bias)
        rk[s, risk.RK_PER_SYM_NOTIONAL] = pick(rng, [10**5, 10**8, 10**17], 10**17, bias)
        rk[s, risk.RK_MULT] = pick(rng, [-1, 0, 1, 10, 50, 10**12], 10, bias)
        start = wall + pick(rng, [-10, 10**9])
        rk[s, risk.RK_EXP_START] = start
        rk[s, risk.RK_EXP_END] = start + pick(rng, [-5, 10**10])
        rk[s, risk.RK_NET] = pick(rng, [0, 1, -1, 2, -2, 3, -3, INT64_MAX - 1, INT64_MIN + 1, INT64_MIN])
        rk[s, risk.RK_CLOSE_ROOM] = pick(rng, [0, 1, -1, 2, -2, 3, -3])
        rk[s, risk.RK_VER] = pick(rng, [0, 2, 5], 0, bias)
    return ctl, rk


def random_order(rng, bias):
    return (
        int(rng.integers(0, 2)),
        pick(rng, [BUY, SELL, 2, -1], int(rng.integers(0, 2)), bias),
        pick(rng, [-1, 0, 1, 500, 10**6, 2 * 10**6, 10**12, 10**14], 5000, bias),
        pick(rng, [-1, 0, 1, 2, 3, 10, 10**6], 1, bias),
        pick(rng, [0, 1, 2, 5, -1, INT64_MAX], 0, bias),
        pick(rng, [0, 1, 2, 5, -1, INT64_MAX], 0, bias),
    )


def test_random_orders_decide_identically_to_the_compiled_kernel(python_risk):
    rng = np.random.default_rng(7)
    codes = set()
    for bias in (0.0, 0.7, 0.9, 0.97):
        for _ in range(1500):
            wall, mono = WALL + int(rng.integers(0, 10**9)), MONO + int(rng.integers(0, 10**9))
            ctl, rk = random_state(rng, wall, mono, bias)
            s, side, price, qty, pending_buys, pending_sells = random_order(rng, bias)
            compiled = (ctl.copy(), rk.copy())
            python = (ctl.copy(), rk.copy())
            got = python_risk.risk_decide_new(*python, s, side, price, qty, wall, mono, pending_buys, pending_sells)
            want = risk.risk_decide_new(*compiled, s, side, price, qty, wall, mono, pending_buys, pending_sells)
            assert got == want
            np.testing.assert_array_equal(python[0], compiled[0])
            np.testing.assert_array_equal(python[1], compiled[1])
            legacy_got = python_risk.risk_check_new(*python, s, side, price, qty, wall, mono)
            legacy_want = risk.risk_check_new(*compiled, s, side, price, qty, wall, mono)
            assert legacy_got == legacy_want
            codes.add(got[0])
            codes.add(100 + legacy_got[0])
    assert {risk.R_OK, risk.R_STORM_HALT, risk.R_PRICE_ZERO, risk.R_POSITION_LIMIT, 100 + risk.R_OK} <= codes


def test_row_writer_publishes_every_field_under_an_even_version(python_risk):
    rows = []
    for module in (risk, python_risk):
        rk = np.zeros((2, risk.RK_WIDTH), np.int64)
        rk[1, risk.RK_VER] = 4
        module.rk_write_row(rk, 1, 11, 22, 33, 44, 55, 66)
        rows.append(rk)
    np.testing.assert_array_equal(rows[0], rows[1])
    assert rows[1][1, : risk.RK_VER + 1].tolist() == [1, 11, 22, 33, 44, 55, 66, 0, 6]
    assert rows[1][0].tolist() == [0] * risk.RK_WIDTH


def test_row_reader_retries_a_torn_snapshot_and_reports_a_row_that_never_settles(python_risk, monkeypatch):
    rk = np.zeros((1, risk.RK_WIDTH), np.int64)
    python_risk.rk_write_row(rk, 0, 11, 22, 33, 44, 55, 66)
    reads = []

    def tear_first_snapshot(array, index):
        reads.append(index)
        if index == risk.RK_VER and len(reads) == 2:
            array[risk.RK_VER] += 2
        return array[index]

    monkeypatch.setattr(python_risk, "load_acquire", tear_first_snapshot)
    assert python_risk.rk_read_row(rk[0]) == (True, 1, 11, 22, 33, 44, 55, 66)
    assert len(reads) == 4
    rk[0, risk.RK_VER] = 5
    assert python_risk.rk_read_row(rk[0]) == (False, 0, 0, 0, 0, 0, 0, 0)


def test_daily_loss_writers_advance_the_version_past_an_interrupted_write(python_risk):
    for start, expected in ((4, 6), (5, 8)):
        blocks = []
        for module in (risk, python_risk):
            ctl, _ = risk.new_control(1)
            ctl[risk.K_P5_DL_VER] = start
            module.p5_dl_write(ctl, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15)
            blocks.append(ctl)
        np.testing.assert_array_equal(blocks[0], blocks[1])
        assert blocks[1][risk.K_P5_DL_VER] == expected
        assert blocks[1][risk.K_P5_DL_MODE : risk.K_P5_DL_ACK + 1].tolist() == list(range(1, 16))
        failed = []
        for module in (risk, python_risk):
            ctl = blocks[1].copy()
            ctl[risk.K_P5_DL_VER] = start
            module.p5_dl_fail_closed(ctl)
            failed.append(ctl)
        np.testing.assert_array_equal(failed[0], failed[1])
        assert failed[1][risk.K_P5_DL_MODE] == risk.DL_MODE_FAILED
        assert failed[1][risk.K_P5_DL_VER] == expected
        assert failed[1][risk.K_P5_DL_TOTAL] == 3


def test_daily_loss_request_reader_rejects_a_sequence_that_moved_mid_read(python_risk, monkeypatch):
    ctl, _ = risk.new_control(1)
    python_risk.p5_dl_request(ctl, risk.DLF_HALT, 99, 7)
    assert python_risk.p5_read_request(ctl) == (True, 1, risk.DLF_HALT, 99, 7)
    assert risk.p5_read_request(ctl) == (True, 1, risk.DLF_HALT, 99, 7)
    reads = []

    def bump_sequence(array, index):
        reads.append(index)
        if len(reads) == 2:
            array[risk.K_P5_KS_SEQ] += 1
        return array[index]

    monkeypatch.setattr(python_risk, "load_acquire", bump_sequence)
    assert python_risk.p5_read_request(ctl) == (False, 0, 0, 0, 0)


def test_daily_loss_snapshot_gives_up_after_every_attempt_saw_a_write(python_risk, monkeypatch):
    ctl, _ = risk.new_control(1)
    python_risk.p5_dl_write(ctl, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15)
    assert python_risk.p5_dl_snapshot(ctl) == (True, *range(1, 16))
    calls = []

    def move_version(array, index):
        calls.append(index)
        if index == risk.K_P5_DL_VER and len(calls) % 2 == 0:
            array[risk.K_P5_DL_VER] += 2
        return array[index]

    monkeypatch.setattr(python_risk, "load_acquire", move_version)
    assert python_risk.p5_dl_snapshot(ctl) == (False, *([0] * 15))
    assert len(calls) == 6


@pytest.mark.parametrize(
    ("side", "qty", "net", "expected"),
    [
        (SELL, 2, 2, True),
        (SELL, 3, 2, False),
        (BUY, 1, 2, False),
        (BUY, 1, -1, True),
        (BUY, 2, -1, False),
        (BUY, 5, INT64_MIN, True),
        (SELL, 5, INT64_MIN, False),
        (SELL, 0, 3, False),
        (SELL, 1, 0, False),
    ],
)
def test_stormguard_reduce_test_matches_the_position_it_would_shrink(python_risk, side, qty, net, expected):
    assert python_risk.sg_reduces(side, qty, net) is expected
    assert risk.sg_reduces(side, qty, net) is expected


@pytest.mark.parametrize(
    ("side", "qty", "net", "pending_buys", "pending_sells", "expected"),
    [
        (SELL, 2, 5, 0, 3, True),
        (SELL, 3, 5, 0, 3, False),
        (BUY, 2, -5, 3, 0, True),
        (BUY, 3, -5, 3, 0, False),
        (BUY, 1, INT64_MIN, 0, 0, True),
        (BUY, 1, 0, 0, 0, False),
        (SELL, 1, -1, 0, 0, False),
        (SELL, 0, 5, 0, 0, False),
    ],
)
def test_pending_aware_reduce_test_counts_same_side_pending_quantity(
    python_risk, side, qty, net, pending_buys, pending_sells, expected
):
    args = (side, qty, net, pending_buys, pending_sells)
    assert python_risk.reduces_with_pending(*args) is expected
    assert risk.reduces_with_pending(*args) is expected


def test_post_approve_safety_lets_an_exempt_symbol_through_and_otherwise_needs_a_reducing_order(python_risk):
    ctl, rk = risk.new_control(1)
    rk[0, risk.RK_NET] = 4
    assert bool(python_risk.p5_post_approve_safety(ctl, rk, 0, SELL, 4, 0, 0))
    assert not python_risk.p5_post_approve_safety(ctl, rk, 0, SELL, 5, 0, 0)
    assert not python_risk.p5_post_approve_safety(ctl, rk, 0, BUY, 1, 0, 0)
    ctl[risk.K_HALT_EXEMPT] = 1
    assert python_risk.p5_post_approve_safety(ctl, rk, 0, BUY, 1, 0, 0)
    assert risk.p5_post_approve_safety(ctl, rk, 0, BUY, 1, 0, 0)
