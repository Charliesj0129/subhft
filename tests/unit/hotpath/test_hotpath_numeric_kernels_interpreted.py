"""The numeric hot-path kernels run as plain Python and give exactly what the compiled kernels give.

The compiled kernels are held to the Python production paths by the parity tests; here each interpreted body is driven
in lockstep with its compiled twin, and against an independent oracle where one exists.
"""

from __future__ import annotations

import collections
import platform
from decimal import Decimal

import numpy as np
import pytest
from numba import njit
from numba.core.errors import TypingError

from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.hotpath import _intrinsics, exec_normalize, features, greeks, md_normalize, ring
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.lob import lob_apply_one, new_books
from hft_platform.options.greeks import compute_greeks
from tests.unit.hotpath._interpreted import load_interpreted
from tests.unit.hotpath.test_hotpath_features_parity import TS_BASE, _array, _book, _event

pytestmark = pytest.mark.timeout(func_only=True)

NOW = 1_800_000_000_000_000_000


@pytest.fixture(scope="module")
def plain(compiled_kernels):
    return load_interpreted("features", "exec_normalize", "md_normalize", "greeks", "ring")


def event_row(symbol, ts, bids, asks):
    ev = np.zeros(L.EVENT_WIDTH, dtype=np.int64)
    ev[L.EV_KIND], ev[L.EV_SYM], ev[L.EV_EXCH_TS] = L.KIND_BIDASK, symbol, ts
    ev[L.EV_N_BID], ev[L.EV_N_ASK] = len(bids), len(asks)
    for i, (price, qty) in enumerate(bids):
        ev[L.EV_BID_PX + i], ev[L.EV_BID_QTY + i] = price, qty
    for i, (price, qty) in enumerate(asks):
        ev[L.EV_ASK_PX + i], ev[L.EV_ASK_QTY + i] = price, qty
    return ev


@pytest.mark.parametrize(("n", "ofi_on"), [(features.N_V1, False), (features.N_V2, True), (features.N_V3, True)])
def test_feature_rows_stay_bit_identical_to_the_compiled_kernel(plain, n, ofi_on):
    P = plain.features
    rng = np.random.default_rng([n, 17])
    lob = LOBEngine()
    books, imbalance = new_books(1)
    got, want = P.new_states(1), features.new_states(1)
    np.testing.assert_array_equal(got, want)
    warmup = np.arange(n, dtype=np.int64) % 7 + 1
    seen = collections.Counter()
    mid, ts = 23_000, TS_BASE
    for i in range(900):
        if i % 9 == 0:
            volume, direction = int(rng.integers(0, 9)), int(rng.choice([-1, 0, 1, 1, 1]))
            P.feature_tick(got[0], volume, direction, 1500)
            features.feature_tick(want[0], volume, direction, 1500)
        if i == 700:
            P.feature_reset(got, 0, 8)
            features.feature_reset(want, 0, 8)
        mid += int(rng.choice([-1, 0, 0, 0, 0, 1]))
        ts += int(rng.integers(1, 200_000_000))
        bids, asks, shape = _book(rng, mid)
        if i < 2:
            asks = []
        ev = event_row(0, ts, bids, asks)
        lob.process_event(_event(i + 1, "2330", ts, _array(bids), _array(asks)))
        lob_apply_one(books, imbalance, ev)
        status = P.feature_process(got, books, ev, 0, n, 2.0 / 9.0, ofi_on, warmup)
        assert status == features.feature_process(want, books, ev, 0, n, 2.0 / 9.0, ofi_on, warmup), (i, shape)
        np.testing.assert_array_equal(got, want, err_msg=f"row {i} {shape}")
        seen[status] += 1
    assert seen[features.FEAT_OK] > 700 and seen[features.FEAT_PARTIAL] > 10 and seen[features.FEAT_NONE] == 2


def step_args(mid, ts, bid_qty=5, ask_qty=5):
    bids = np.array([[mid - 1, bid_qty], [mid - 2, 4], [mid - 3, 3], [mid - 4, 2], [mid - 5, 1]], dtype=np.int64)
    asks = np.array([[mid + 1, ask_qty], [mid + 2, 4], [mid + 3, 3], [mid + 4, 2], [mid + 5, 1]], dtype=np.int64)
    return bids, asks, mid - 1, mid + 1, 2 * mid, 2, 15, 15, ts


def both_steps(plain, got, want, *args):
    result = plain.features.service_step(got, features.N_V3, 2.0 / 9.0, True, *args)
    assert result == features.service_step(want, features.N_V3, 2.0 / 9.0, True, *args)
    np.testing.assert_array_equal(got, want)
    return result[0]


def test_feature_step_hands_back_every_input_outside_int64_range_without_writing(plain):
    got, want = plain.features.new_state(), features.new_state()
    assert both_steps(plain, got, want, *step_args(1_000, TS_BASE)) == features.FEAT_OK
    assert both_steps(plain, got, want, *step_args(1_010, TS_BASE + 1)) == features.FEAT_OK
    before = got.copy()
    bids, asks, *rest = step_args(1_000, TS_BASE + 2)
    refused = [
        (bids[:, :1].copy(order="C"), asks, *rest),
        (bids, asks, features.MAX_PRICE, *rest[1:]),
        step_args(1_000, -1),
        step_args(1_000, TS_BASE, bid_qty=features.MAX_QTY),
        step_args(features.MAX_RETURN, TS_BASE),
    ]
    for args in refused:
        assert both_steps(plain, got, want, *args) == features.FEAT_DOMAIN
        np.testing.assert_array_equal(got, before)
    for state in (got, want):
        state[features.I_AUTOCOV_SUM] = 1 << 62
    assert both_steps(plain, got, want, *step_args(1_000, TS_BASE + 3)) == features.FEAT_DOMAIN
    empty = np.zeros((0, 2), dtype=np.int64)
    for state in (got, want):
        state[:] = features.new_state()
    assert both_steps(plain, got, want, empty, empty, 0, 0, 0, 0, 0, 0, TS_BASE) == features.FEAT_OK


def test_a_non_finite_accumulator_resets_the_symbol_in_both(plain):
    books, _ = new_books(1)
    books[0, L.BOOK_BEST_BID], books[0, L.BOOK_BEST_ASK], books[0, L.BOOK_MID_X2] = 99, 101, 200
    ev = event_row(0, TS_BASE, [[99, 5]], [[101, 5]])
    warmup = np.ones(features.N_V3, dtype=np.int64)
    got, want = plain.features.new_states(1), features.new_states(1)
    for module, states in ((plain.features, got), (features, want)):
        args = (states, books, ev, 0, features.N_V3, 2.0 / 9.0, True, warmup)
        assert module.feature_process(*args) == features.FEAT_OK
        states[0, features.F_BASE :].view(np.float64)[features.F_TOX_TOTAL] = np.inf
        with np.errstate(invalid="ignore"):
            assert module.feature_process(*args) == features.FEAT_NONE
    np.testing.assert_array_equal(got, want)
    assert got[0, features.I_QUALITY_NEXT] == L.QUALITY_STATE_RESET
    books[0, L.BOOK_BEST_BID] = features.MAX_PRICE
    for module, states in ((plain.features, got), (features, want)):
        args = (states, books, ev, 0, features.N_V3, 2.0 / 9.0, True, warmup)
        assert module.feature_process(*args) == features.FEAT_DOMAIN
    np.testing.assert_array_equal(got, want)


def test_feature_warmup_signals_reach_their_clipped_non_zero_range(plain):
    P = plain.features
    state = P.new_state()
    fl = state[features.F_BASE :].view(np.float64)
    state[features.I_ISS_COUNT] = features.ISS_WARMUP
    state[features.I_MLDM_COUNT] = features.MLDM_WARMUP
    state[features.I_TOX_COUNT] = features.TOX_WARMUP
    fl[features.F_TOX_SIGNED], fl[features.F_TOX_TOTAL], fl[features.F_MLDM_FAST] = 5.0, 2.0, 1e6
    deep = (9, 9, 9, 9, 0, 0, 0, 0)
    for k in range(60):
        twin = state.copy()
        twin_fl = twin[features.F_BASE :].view(np.float64)
        ofi = (-1) ** k * (50 + k)
        mid = 200 + (3 if k % 2 else -3) * (1 + k % 4)
        assert P.impact_surprise(state, fl, ofi, mid, 10, 10) == features.impact_surprise(
            twin, twin_fl, ofi, mid, 10, 10
        )
        np.testing.assert_array_equal(state, twin)
    steady = P.new_state()
    steady_fl = steady[features.F_BASE :].view(np.float64)
    steady[features.I_ISS_COUNT] = features.ISS_WARMUP
    steady_fl[features.F_ISS_BASE] = 1.0 / 41.0
    steady_fl[features.F_ISS_OFI2] = 0.0
    assert P.impact_surprise(steady, steady_fl, 0, 200, 10, 10) == 0
    assert P.toxicity(state, fl) == features.toxicity(state.copy(), fl.copy()) == 1000
    assert P.deep_momentum(state, fl, 0, 0, 5, 5, deep) == 2000


def packed(text):
    return exec_normalize.pack_id(text) if text else (0, 0)


def test_identifier_table_lays_out_and_resolves_keys_as_the_compiled_kernel(plain):
    P, X = plain.exec_normalize, exec_normalize
    assert P.pack_id("abc") == X.pack_id("abc")
    for text in ("", "x" * 17, "a b"):
        with pytest.raises(ValueError, match="identifier"):
            P.pack_id(text)
    with pytest.raises(ValueError, match="power of two"):
        P.new_table(12)
    rng = np.random.default_rng(31)
    got, want = P.new_table(32), X.new_table(32)
    stored = {}
    names = [f"{'ord' * int(rng.integers(1, 4))}{int(rng.integers(0, 90))}" for _ in range(60)]
    with np.errstate(over="ignore"):
        for i, name in enumerate(names):
            words = [np.int64(w) for w in packed(name)]
            live = int(i % 3 != 0)
            ok = P.table_put(got, *words, i, i + 1, live)
            assert ok == X.table_put(want, *words, i, i + 1, live)
            if ok:
                stored[name] = (i, i + 1, live)
        np.testing.assert_array_equal(got, want)
        assert len(stored) == 31
        for name in names + [f"{n}71S" for n in names[:20]] + ["zz", "ord"]:
            words = [np.int64(w) for w in packed(name[:16])]
            row = P.table_find(got, *words)
            assert row == X.table_find(want, *words)
            assert (row >= 0) == (name[:16] in stored)
            for live_only in (False, True):
                found = P.resolve_id(got, *words, live_only)
                assert found == X.resolve_id(want, *words, live_only)
                exact = stored.get(name[:16])
                prefixes = [
                    stored[name[:k]]
                    for k in range(1, len(name[:16]))
                    if name[:k] in stored and (not live_only or stored[name[:k]][2])
                ]
                if exact and (not live_only or exact[2]):
                    assert got[found, X.T_A] == exact[0]
                elif len(prefixes) == 1:
                    assert got[found, X.T_A] == prefixes[0][0]
                else:
                    assert found == (-2 if prefixes else -1)
        assert P.resolve_id(got, np.int64(0), np.int64(0), False) == -1


def fill_row(rng, codes, ids):
    X = exec_normalize
    row = np.zeros(X.IN_WIDTH, dtype=np.int64)
    real = row.view(np.float64)
    row[X.IN_QTY] = int(rng.integers(0, 20))
    row[X.IN_SIDE] = int(rng.choice([0, 1, 1, 0, 2]))
    row[X.IN_INGEST] = 7
    real[X.IN_PRICE] = float(
        rng.choice(
            [
                rng.integers(1, 9_000_000) / 100,
                rng.integers(1, 9_000) / 7,
                0.12345,
                1.0000000000001,
                -1.0,
                np.nan,
                1e30,
                5.0,
            ]
        )
    )
    row[X.IN_TS_IS_INT] = int(rng.random() < 0.4)
    stamp = int(NOW + rng.integers(0, 10**12)) // int(rng.choice([1, 1_000, 1_000_000, 1_000_000_000]))
    if row[X.IN_TS_IS_INT]:
        row[X.IN_TS] = stamp
    else:
        real[X.IN_TS] = float(rng.choice([float(stamp), 1e10, -1.0, 1e19, float(NOW)]))
    row[X.IN_SYMBOL : X.IN_SYMBOL + 2] = packed(str(rng.choice(codes)))
    for at in (X.IN_ORDER, X.IN_SEQ, X.IN_OTHER, X.IN_CUSTOM):
        row[at : at + 2] = packed(str(rng.choice(ids)))
    row[X.IN_ACCOUNT : X.IN_ACCOUNT + 2] = packed(str(rng.choice(["acct", "acct", "acct", ""])))
    return row


def test_fill_rows_normalize_to_the_same_words_and_status_as_the_compiled_kernel(plain):
    P, X = plain.exec_normalize, exec_normalize
    rng = np.random.default_rng(8)
    symbols, orders = X.new_table(8), X.new_table(64)
    codes = ["TMFL6", "2330", "NOPE"]
    for i, code in enumerate(codes[:2]):
        assert X.table_put(symbols, *packed(code), i, 10_000, 1)
    ids = ["", "a1", "a2", "a1x", "a12", "a123", "b7", "zz"]
    for i, name in enumerate(["a1", "a12", "b7", "a2"]):
        assert X.table_put(orders, *packed(name), i, i + 10, int(i % 2 == 0))
    seen = collections.Counter()
    with np.errstate(over="ignore", invalid="ignore"):
        for _ in range(1_500):
            row = fill_row(rng, codes, ids)
            got, want = np.full(X.OUT_WIDTH, -9, np.int64), np.full(X.OUT_WIDTH, -9, np.int64)
            status = P.normalize_fill_row(row, symbols, orders, got)
            assert status == X.normalize_fill_row(row, symbols, orders, want), row
            np.testing.assert_array_equal(got, want)
            seen[status] += 1
            if status == X.FILL_OK:
                price = Decimal(str(float(row.view(np.float64)[X.IN_PRICE])))
                assert got[X.OUT_PRICE] == int(price * 10_000)
    assert min(seen[X.FILL_OK], seen[X.FILL_SLOW]) > 100, seen


def raw_row(rng):
    N = md_normalize
    raw = np.zeros(N.RAW_WIDTH, dtype=np.int64)
    real = raw.view(np.float64)

    def price():
        if rng.random() < 0.12:
            return float(rng.choice([0.0, -3.0, np.nan, np.inf, 1e300, 1e-9, 3e11]))
        return int(rng.integers(1, 9_000_000)) / float(rng.choice([2, 100, 20_000]))

    raw[N.RAW_KIND] = int(rng.choice([L.KIND_BIDASK, L.KIND_BIDASK, L.KIND_TICK, 9]))
    raw[N.RAW_SYM] = int(rng.choice([0, 1, 1, 0, -1, 5]))
    raw[N.RAW_N_BID], raw[N.RAW_N_ASK] = rng.integers(0, 6, 2)
    offset = int(rng.choice([-30, -6, -1, 0, 1, 30])) * 1_000_000_000
    stamp = (NOW + offset) // int(rng.choice([1, 1_000, 1_000_000, 1_000_000_000]))
    raw[N.RAW_TS] = 0 if rng.random() < 0.05 else stamp
    raw[N.RAW_LOCAL] = NOW
    low = -1 if rng.random() < 0.1 else 0
    for k in range(L.MAX_LEVELS):
        real[N.RAW_BID_PX + k], real[N.RAW_ASK_PX + k] = price(), price()
        raw[N.RAW_BID_QTY + k], raw[N.RAW_ASK_QTY + k] = rng.integers(low, 500, 2)
    real[N.RAW_LAST_PX] = price()
    raw[N.RAW_LAST_QTY] = int(rng.integers(low, 50))
    return raw


def test_market_rows_normalize_to_the_same_words_and_status_as_the_compiled_kernel(plain):
    P, N = plain.md_normalize, md_normalize
    rng = np.random.default_rng(12)
    scales = np.array([10_000, 100], dtype=np.int64)
    seen = collections.Counter()
    with np.errstate(over="ignore", invalid="ignore"):
        for i in range(2_000):
            raw = raw_row(rng)
            limits = (5_000_000_000, 5_000_000_000) if i % 4 else (0, 0)
            got, want = np.full(L.EVENT_WIDTH, -7, np.int64), np.full(L.EVENT_WIDTH, -7, np.int64)
            status = P.normalize_row(raw, scales, *limits, got)
            assert status == N.normalize_row(raw, scales, *limits, want), raw
            if status != N.NORM_OK:
                seen["refused"] += 1
                continue
            np.testing.assert_array_equal(got, want)
            seen[int(raw[N.RAW_KIND])] += 1
            if raw[N.RAW_KIND] == L.KIND_TICK:
                price = float(raw.view(np.float64)[N.RAW_LAST_PX])
                assert got[L.EV_LAST_PX] == round(price * int(scales[raw[N.RAW_SYM]]))
    assert min(seen["refused"], seen[L.KIND_TICK], seen[L.KIND_BIDASK]) > 100, seen


def test_greeks_match_the_compiled_kernel_and_the_scipy_reference(plain):
    P = plain.greeks
    rng = np.random.default_rng(6)
    n = 400
    rows = np.zeros((n, greeks.IN_WIDTH))
    rows[:, greeks.IN_FUTURE] = rng.uniform(15_000, 25_000, n)
    rows[:, greeks.IN_STRIKE] = rows[:, greeks.IN_FUTURE] * rng.uniform(0.5, 1.6, n)
    rows[:, greeks.IN_YEARS] = rng.choice([0.0, 1e-4, 1 / 365, 0.1, 1.0], n)
    rows[:, greeks.IN_VOL] = rng.choice([0.0, 0.03, 0.15, 0.5, 2.0], n)
    rows[:, greeks.IN_RATE] = rng.uniform(-0.01, 0.05, n)
    rows[:, greeks.IN_CALL] = rng.integers(0, 2, n)
    rows[:10, greeks.IN_FUTURE] = 0.0
    got, want = np.empty((n, greeks.GREEKS_WIDTH)), np.empty((n, greeks.GREEKS_WIDTH))
    P.greeks_batch(rows, got)
    greeks.greeks_batch(rows, want)
    np.testing.assert_allclose(got, want, rtol=1e-12, atol=1e-12)
    for i, (f, k, t, v, r, call) in enumerate(rows.tolist()):
        cp = "C" if call else "P"
        ref = compute_greeks(f, k, t, v, r, cp)
        expected = [ref.delta, ref.gamma, ref.theta, ref.vega, ref.rho]
        np.testing.assert_allclose(got[i], expected, rtol=1e-10, atol=1e-10, err_msg=str(rows[i]))
        if i < 20:
            assert P.compute(f, k, t, v, r, cp) == tuple(got[i].tolist())
    with pytest.raises(ValueError, match="cp must be"):
        P.compute(1.0, 1.0, 1.0, 1.0, 0.0, "x")


def test_ring_calls_behave_as_a_bounded_fifo_exactly_like_the_compiled_kernel(plain):
    P = plain.ring
    mine, theirs = P.SpscRing(8, L.EVENT_WIDTH), ring.SpscRing(8, L.EVENT_WIDTH)
    assert mine.slots.ctypes.data % 64 == 0 and (mine.capacity, mine.mask) == (8, 7)
    model = collections.deque()
    rng = np.random.default_rng(14)
    value = 0
    seen = collections.Counter()
    for _ in range(600):
        action = int(rng.integers(0, 5))
        count = int(rng.integers(0, 12))
        rows = np.arange(value, value + count * L.EVENT_WIDTH, dtype=np.int64).reshape(count, L.EVENT_WIDTH)
        value += count * L.EVENT_WIDTH
        args, other = (mine.slots, mine.cursors, mine.mask), (theirs.slots, theirs.cursors, theirs.mask)
        if action == 0 and count:
            ok = P.ring_put(*args, rows[0])
            assert ok == ring.ring_put(*other, rows[0]) == (len(model) < 8)
            model.extend([rows[0].tolist()] if ok else [])
            seen["full" if not ok else "put"] += 1
        elif action == 1:
            done = P.ring_put_many(*args, rows)
            assert done == ring.ring_put_many(*other, rows) == min(count, 8 - len(model))
            model.extend(rows[:done].tolist())
        elif action == 2:
            out, twin = np.zeros(L.EVENT_WIDTH, np.int64), np.zeros(L.EVENT_WIDTH, np.int64)
            ok = P.ring_take(*args, out)
            assert ok == ring.ring_take(*other, twin) == bool(model)
            if ok:
                assert out.tolist() == twin.tolist() == model.popleft()
            seen["empty" if not ok else "take"] += 1
        elif action == 3:
            out, twin = np.zeros_like(rows), np.zeros_like(rows)
            done = P.ring_take_many(*args, out)
            assert done == ring.ring_take_many(*other, twin) == min(count, len(model))
            assert out[:done].tolist() == twin[:done].tolist() == [model.popleft() for _ in range(done)]
        else:
            head = P.ring_claim(mine.cursors, mine.mask)
            assert head == ring.ring_claim(theirs.cursors, theirs.mask)
            assert (head < 0) == (len(model) == 8)
            if head >= 0:
                for slots in (mine.slots, theirs.slots):
                    slots[head & 7] = value
                P.ring_commit(*args, head)
                ring.ring_commit(*other, head)
                expected = mine.slots[head & 7].copy()
                assert expected[L.EV_SEQ] == head and expected[L.EV_INGEST_TSC] > 0
                twin = theirs.slots[head & 7].copy()
                twin[L.EV_INGEST_TSC] = expected[L.EV_INGEST_TSC]
                theirs.slots[head & 7, L.EV_INGEST_TSC] = expected[L.EV_INGEST_TSC]
                np.testing.assert_array_equal(expected, twin)
                model.append(expected.tolist())
        assert mine.depth() == theirs.depth() == len(model)
        assert (mine.head(), mine.tail()) == (theirs.head(), theirs.tail())
        assert P.ring_published(mine.cursors) == ring.ring_published(theirs.cursors) == mine.head()
    assert min(seen["full"], seen["empty"], seen["put"], seen["take"]) > 0, seen
    P.ring_publish(mine.cursors, mine.head())
    assert mine.depth() == len(model) + 1
    P.ring_release(mine.cursors, mine.head())
    assert mine.depth() == 0


def test_ring_refuses_a_capacity_or_platform_it_cannot_serve(plain, monkeypatch):
    P = plain.ring
    for capacity in (0, -4, 6):
        with pytest.raises(ValueError, match="power of two"):
            P.SpscRing(capacity, 8)
    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    with pytest.raises(P.UnsupportedPlatformError, match="riscv64"):
        P.SpscRing(8, 8)


def test_prefetch_is_a_hint_that_changes_no_value_and_takes_only_a_flat_int64_array():
    @njit
    def hinted(array):
        _intrinsics.prefetch(array, 1, 0)
        _intrinsics.prefetch(array, 0, 1)
        return array.sum()

    words = np.array([3, 4], dtype=np.int64)
    assert hinted(words) == 7 and words.tolist() == [3, 4]

    @njit
    def literal(array):
        _intrinsics.prefetch(array, 0, 1)

    @njit
    def variable(array, write):
        _intrinsics.prefetch(array, 0, write)

    with pytest.raises(TypingError):
        literal(np.zeros(2, dtype=np.float64))
    with pytest.raises(TypingError):
        variable(words, 1)
