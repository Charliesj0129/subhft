"""The small hot-path kernels run as plain Python, agree with the compiled kernels and hold their documented rules."""

from __future__ import annotations

import random
import struct
import sys

import numpy as np
import pytest
from numba import njit
from numba.core.errors import TypingError

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import Side
from hft_platform.execution.positions import Position
from hft_platform.hotpath import (
    _intrinsics,
    dispatch_control,
    layout,
    reconciliation,
    risk,
    unit02_codec,
    unit02_schema,
    unit04_normalize,
    unit04_position,
    unit08_halt,
)
from tests.unit.hotpath._interpreted import load_interpreted

pytestmark = pytest.mark.timeout(func_only=True)

INT64_MAX = (1 << 63) - 1


@pytest.fixture(scope="module")
def plain(compiled_kernels):
    return load_interpreted(
        "unit04_position",
        "unit04_normalize",
        "unit02_schema",
        "unit02_codec",
        "unit08_halt",
        "dispatch_control",
        "reconciliation",
    )


def fill(side, quantity, price, fee, ts):
    return FillEvent(
        fill_id="synthetic",
        account_id="synthetic",
        order_id="synthetic",
        strategy_id="synthetic",
        symbol="TEST",
        side=Side(side),
        qty=quantity,
        price=price,
        fee=fee,
        tax=0,
        ingest_ts_ns=ts,
        match_ts_ns=ts,
    )


def test_position_updates_agree_with_the_production_position_and_the_compiled_kernel(plain):
    rng = random.Random(11)
    plain_state = np.zeros(5, dtype=np.int64)
    compiled_state = np.zeros(5, dtype=np.int64)
    position = Position("synthetic", "synthetic", "TEST")
    flips = 0
    for ts in range(1, 4001):
        side = rng.randrange(2)
        quantity = rng.randrange(1, 7)
        price = rng.randrange(900_000, 1_100_000)
        fee = rng.randrange(0, 100)
        multiplier = rng.choice((1, 10, 50, 200))
        before = int(position.net_qty)
        position.update(fill(side, quantity, price, fee, ts), contract_multiplier=multiplier)
        assert plain.unit04_position.update_position(plain_state, side, quantity, price, fee, ts, multiplier)
        assert unit04_position.update_position(compiled_state, side, quantity, price, fee, ts, multiplier)
        reference = (
            position.net_qty,
            position.avg_price_scaled,
            position.realized_pnl_scaled,
            position.fees_scaled,
            position.last_update_ts,
        )
        assert tuple(plain_state) == reference
        np.testing.assert_array_equal(plain_state, compiled_state)
        flips += int(before * position.net_qty < 0)
    assert flips > 30


def test_position_update_follows_a_hand_computed_open_add_reduce_flip_and_close_sequence(plain):
    update = plain.unit04_position.update_position
    state = np.zeros(5, dtype=np.int64)
    assert update(state, 0, 2, 100, 1, 1, 10)
    assert state.tolist() == [2, 100, 0, 1, 1]
    assert update(state, 0, 1, 103, 1, 2, 10)
    assert state.tolist() == [3, 101, 0, 2, 2]
    assert update(state, 1, 1, 110, 1, 3, 10)
    assert state.tolist() == [2, 101, 90, 3, 3]
    assert update(state, 1, 5, 90, 0, 4, 10)
    assert state.tolist() == [-3, 90, -130, 3, 4]
    assert update(state, 0, 3, 80, 0, 5, 10)
    assert state.tolist() == [0, 0, 170, 3, 5]


def update_domain_cases():
    cases = {}
    base_state = [3, 100, 50, 7, 5]
    base_args = {"side": 0, "quantity": 2, "price": 105, "fee": 1, "match_ts_ns": 9, "multiplier": 10}
    maximum = unit04_position

    def case(name, state_changes=None, **args):
        state = list(base_state)
        for index, value in (state_changes or {}).items():
            state[index] = value
        cases[name] = (state, {**base_args, **args})

    case("side_two", side=2)
    case("side_negative", side=-1)
    case("quantity_zero", quantity=0)
    case("quantity_above_maximum", quantity=maximum.MAX_QTY + 1)
    case("net_below_minimum", {0: -maximum.MAX_QTY - 1})
    case("net_above_maximum", {0: maximum.MAX_QTY + 1})
    case("average_negative", {1: -1})
    case("average_above_maximum", {1: maximum.MAX_PRICE + 1})
    case("price_negative", price=-1)
    case("price_above_maximum", price=maximum.MAX_PRICE + 1)
    case("fee_negative", fee=-1)
    case("fee_above_maximum", fee=maximum.MAX_ACCUMULATED + 1)
    case("realized_below_minimum", {2: -maximum.MAX_ACCUMULATED - 1})
    case("realized_above_maximum", {2: maximum.MAX_ACCUMULATED + 1})
    case("fees_negative", {3: -1})
    case("fees_above_maximum", {3: maximum.MAX_ACCUMULATED + 1})
    case("timestamp_negative", match_ts_ns=-1)
    case("multiplier_zero", multiplier=0)
    case("multiplier_above_maximum", multiplier=maximum.MAX_MULTIPLIER + 1)
    case("net_would_overflow_long", {0: maximum.MAX_QTY}, quantity=1)
    case("net_would_overflow_short", {0: -maximum.MAX_QTY}, side=1, quantity=1)
    return cases


@pytest.mark.parametrize("name", sorted(update_domain_cases()))
def test_position_update_refuses_every_out_of_domain_input_without_touching_the_state(plain, name):
    state, args = update_domain_cases()[name]
    for update in (plain.unit04_position.update_position, unit04_position.update_position):
        array = np.array(state, dtype=np.int64)
        assert not update(array, **args)
        assert array.tolist() == state


def test_position_update_accepts_the_domain_edges_the_guards_allow(plain):
    edge = unit04_position
    for update in (plain.unit04_position.update_position, unit04_position.update_position):
        state = np.array([0, 0, 0, 0, 0], dtype=np.int64)
        assert update(state, 0, edge.MAX_QTY, edge.MAX_PRICE, edge.MAX_ACCUMULATED, 0, edge.MAX_MULTIPLIER)
        assert state.tolist() == [edge.MAX_QTY, edge.MAX_PRICE, 0, edge.MAX_ACCUMULATED, 0]
        assert update(state, 1, edge.MAX_QTY, 0, 0, 1, 1)
        assert state.tolist() == [0, 0, -edge.MAX_PRICE * edge.MAX_QTY, edge.MAX_ACCUMULATED, 1]


NORMALIZE_REFUSED = {
    "negative_price": [-1, 1, 0, 100_000_000_000_000_001, 10_000],
    "zero_quantity": [5, 0, 0, 100_000_000_000_000_001, 10_000],
    "unknown_side": [5, 1, 2, 100_000_000_000_000_001, 10_000],
    "timestamp_at_the_floor": [5, 1, 0, 100_000_000_000_000_000, 10_000],
    "zero_scale": [5, 1, 0, 100_000_000_000_000_001, 0],
    "price_that_overflows_when_scaled": [INT64_MAX // 10_000 + 1, 1, 0, 100_000_000_000_000_001, 10_000],
}


@pytest.mark.parametrize("name", sorted(NORMALIZE_REFUSED))
def test_normalize_refuses_an_invalid_fill_and_leaves_the_output_alone(plain, name):
    for normalize in (plain.unit04_normalize.normalize_integer_fill, unit04_normalize.normalize_integer_fill):
        output = np.full(4, 7, dtype=np.int64)
        assert not normalize(output, np.array(NORMALIZE_REFUSED[name], dtype=np.int64))
        assert output.tolist() == [7, 7, 7, 7]


def test_normalize_scales_the_price_and_keeps_quantity_side_and_timestamp(plain):
    for normalize in (plain.unit04_normalize.normalize_integer_fill, unit04_normalize.normalize_integer_fill):
        output = np.zeros(4, dtype=np.int64)
        raw = np.array([INT64_MAX // 10_000, 3, 1, 100_000_000_000_000_001, 10_000], dtype=np.int64)
        assert normalize(output, raw)
        assert output.tolist() == [INT64_MAX // 10_000 * 10_000, 3, 1, 100_000_000_000_000_001]
        assert not normalize(np.zeros(3, dtype=np.int64), raw)
        assert not normalize(output, raw[:4].copy())


def book_row(bids=2, asks=2):
    row = np.zeros(layout.EVENT_WIDTH, dtype=np.int64)
    row[layout.EV_KIND] = layout.KIND_BIDASK
    row[layout.EV_SYM] = 1
    row[layout.EV_EXCH_TS] = 10
    row[layout.EV_LOCAL_TS] = 11
    row[layout.EV_N_BID] = bids
    row[layout.EV_N_ASK] = asks
    for i in range(bids):
        row[layout.EV_BID_PX + i] = 1000 - i
        row[layout.EV_BID_QTY + i] = 1 + i
    for i in range(asks):
        row[layout.EV_ASK_PX + i] = 1001 + i
        row[layout.EV_ASK_QTY + i] = 1 + i
    return row


def tick_row():
    row = np.zeros(layout.EVENT_WIDTH, dtype=np.int64)
    row[layout.EV_KIND] = layout.KIND_TICK
    row[layout.EV_LAST_PX] = 1000
    row[layout.EV_LAST_QTY] = 2
    return row


def schema_cases():
    def set_word(row, word, value):
        row[word] = value
        return row

    return {
        "valid_tick": (tick_row(), True),
        "valid_book": (book_row(), True),
        "valid_empty_book": (book_row(0, 0), True),
        "valid_full_book": (book_row(layout.MAX_LEVELS, layout.MAX_LEVELS), True),
        "tick_zero_quantity_is_allowed": (set_word(tick_row(), layout.EV_LAST_QTY, 0), True),
        "wrong_width": (np.zeros(layout.EVENT_WIDTH + 1, dtype=np.int64), False),
        "negative_symbol": (set_word(tick_row(), layout.EV_SYM, -1), False),
        "negative_exchange_time": (set_word(tick_row(), layout.EV_EXCH_TS, -1), False),
        "negative_local_time": (set_word(tick_row(), layout.EV_LOCAL_TS, -1), False),
        "tick_zero_price": (set_word(tick_row(), layout.EV_LAST_PX, 0), False),
        "tick_negative_quantity": (set_word(tick_row(), layout.EV_LAST_QTY, -1), False),
        "unknown_kind": (set_word(tick_row(), layout.EV_KIND, 9), False),
        "bid_count_negative": (set_word(book_row(), layout.EV_N_BID, -1), False),
        "bid_count_above_levels": (set_word(book_row(), layout.EV_N_BID, layout.MAX_LEVELS + 1), False),
        "ask_count_negative": (set_word(book_row(), layout.EV_N_ASK, -1), False),
        "ask_count_above_levels": (set_word(book_row(), layout.EV_N_ASK, layout.MAX_LEVELS + 1), False),
        "bid_price_zero": (set_word(book_row(), layout.EV_BID_PX + 1, 0), False),
        "bid_quantity_negative": (set_word(book_row(), layout.EV_BID_QTY, -1), False),
        "ask_price_zero": (set_word(book_row(), layout.EV_ASK_PX + 1, 0), False),
        "ask_quantity_negative": (set_word(book_row(), layout.EV_ASK_QTY + 1, -1), False),
    }


@pytest.mark.parametrize("name", sorted(schema_cases()))
def test_packed_event_validation_matches_the_compiled_kernel_and_the_documented_rule(plain, name):
    row, expected = schema_cases()[name]
    assert bool(plain.unit02_schema.valid_packed_event(row)) is expected
    assert bool(unit02_schema.valid_packed_event(row)) is expected


def test_packed_codec_copies_exactly_one_event_row_and_nothing_beyond_it(plain):
    rng = np.random.default_rng(5)
    for module in (plain.unit02_codec, unit02_codec):
        source = rng.integers(-(2**62), 2**62, size=layout.EVENT_WIDTH + 3, dtype=np.int64)
        encoded = np.full(layout.EVENT_WIDTH + 3, -1, dtype=np.int64)
        module.encode_row(source, encoded)
        assert encoded[: layout.EVENT_WIDTH].tolist() == source[: layout.EVENT_WIDTH].tolist()
        assert encoded[layout.EVENT_WIDTH :].tolist() == [-1, -1, -1]
        decoded = np.full(layout.EVENT_WIDTH + 3, -2, dtype=np.int64)
        module.decode_row(encoded, decoded)
        assert decoded[: layout.EVENT_WIDTH].tolist() == source[: layout.EVENT_WIDTH].tolist()
        assert decoded[layout.EVENT_WIDTH :].tolist() == [-2, -2, -2]
        if sys.byteorder == "little":
            assert encoded[: layout.EVENT_WIDTH].tobytes() == struct.pack(
                f"<{layout.EVENT_WIDTH}q", *source[: layout.EVENT_WIDTH].tolist()
            )


HALT_STATES = {
    "normal": (risk.SG_NORMAL, False, risk.SG_HALT),
    "warm": (risk.SG_WARM, False, risk.SG_HALT),
    "storm": (risk.SG_STORM, False, risk.SG_HALT),
    "halt": (risk.SG_HALT, True, risk.SG_HALT),
    "below_normal": (-1, True, risk.SG_HALT),
    "out_of_range_stays": (7, True, 7),
}


@pytest.mark.parametrize("name", sorted(HALT_STATES))
def test_halt_word_only_ever_rises_and_every_state_outside_the_ladder_reads_as_halted(plain, name):
    start, halted_before, after = HALT_STATES[name]
    for module in (plain.unit08_halt, unit08_halt):
        control, _ = risk.new_control(1)
        control[risk.K_SG_STATE] = start
        assert bool(module.is_halted(control)) is halted_before
        module.raise_halt(control)
        assert control[risk.K_SG_STATE] == after
        assert bool(module.is_halted(control))
        control[risk.K_SG_STATE] = start
        assert bool(module.raise_and_observe_halt(control))
        assert control[risk.K_SG_STATE] == after


def publish_all(module, ctl, allowed=1, epoch=7, until=1_000, gates=None):
    module.publish_dispatch_control(ctl, allowed, epoch, until, module.DG_ALL if gates is None else gates)


def test_dispatch_permit_is_granted_only_for_the_current_epoch_inside_its_validity_and_with_every_required_gate(plain):
    for module in (plain.dispatch_control, dispatch_control):
        ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
        publish_all(module, ctl)
        assert ctl[module.DC_SEQ] == 2
        for required in (module.DG_NEW, module.DG_CANCEL):
            assert module.dispatch_control_allows(ctl, 7, 500, required)
            assert module.dispatch_control_allows(ctl, 7, 999, required)
            assert not module.dispatch_control_allows(ctl, 7, 1_000, required)
            assert not module.dispatch_control_allows(ctl, 7, -1, required)
            assert not module.dispatch_control_allows(ctl, 8, 500, required)
            assert not module.dispatch_control_allows(ctl, 0, 500, required)
        assert module.dispatch_control_allows(ctl, 7, 500)
        publish_all(module, ctl, allowed=0)
        assert not module.dispatch_control_allows(ctl, 7, 500)
        publish_all(module, ctl, epoch=0)
        assert not module.dispatch_control_allows(ctl, 0, 500)
        assert ctl[module.DC_SEQ] == 6


def test_dispatch_permit_keeps_cancels_open_while_new_orders_are_gated_off(plain):
    for module in (plain.dispatch_control, dispatch_control):
        ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
        publish_all(module, ctl, gates=module.DG_CANCEL)
        assert module.dispatch_control_allows(ctl, 7, 500, module.DG_CANCEL)
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_NEW)
        publish_all(module, ctl, gates=module.DG_NEW)
        assert module.dispatch_control_allows(ctl, 7, 500, module.DG_NEW)
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_CANCEL)
        blocked = module.DISPATCH_GATE_WORDS["broker_capacity"]
        publish_all(module, ctl, gates=module.DG_ALL & ~(1 << (blocked - 4)))
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_NEW)
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_CANCEL)
        assert ctl[blocked] == 0


@pytest.mark.parametrize("gates", [-1, 1 << 26, 0])
def test_dispatch_permit_publishes_no_gate_for_an_out_of_range_mask(plain, gates):
    for module in (plain.dispatch_control, dispatch_control):
        ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
        module.publish_dispatch_control(ctl, 1, 7, 1_000, gates)
        assert ctl[4:30].tolist() == [0] * 26
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_NEW)
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_CANCEL)
        module.publish_dispatch_control(ctl, 1, 7, 1_000)
        assert ctl[4:30].tolist() == [0] * 26


def test_dispatch_permit_refuses_a_short_array_an_unknown_requirement_and_an_open_write(plain):
    for module in (plain.dispatch_control, dispatch_control):
        ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
        publish_all(module, ctl)
        assert not module.dispatch_control_allows(ctl[:-1].copy(), 7, 500)
        assert not module.dispatch_control_allows(ctl, 7, 500, 1)
        assert not module.dispatch_control_allows(ctl, 7, 500, module.DG_ALL)
        ctl[module.DC_SEQ] = 3
        assert not module.dispatch_control_allows(ctl, 7, 500)


def test_dispatch_permit_is_refused_when_the_sequence_moves_during_the_read(plain, monkeypatch):
    module = plain.dispatch_control
    ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
    publish_all(module, ctl)
    reads = []

    def moving(array, index):
        reads.append(int(array[index]))
        return int(array[index]) + 2 * (len(reads) - 1)

    monkeypatch.setattr(module, "INTRINSIC_ACQUIRE", moving)
    assert not module.dispatch_control_allows(ctl, 7, 500)
    assert reads == [2, 2]


def test_dispatch_permit_writer_orders_the_sequence_around_the_payload(plain, monkeypatch):
    module = plain.dispatch_control
    ctl = np.zeros(module.DC_WIDTH, dtype=np.int64)
    seen = []

    def recording(array, index, value):
        seen.append((int(value), int(array[1])))
        array[index] = value

    monkeypatch.setattr(module, "INTRINSIC_RELEASE", recording)
    module.publish_dispatch_control(ctl, 1, 7, 1_000, module.DG_ALL)
    assert seen == [(1, 0), (2, 1)]


def test_dispatch_permit_agrees_with_the_compiled_kernel_over_random_publications(plain):
    rng = random.Random(23)
    interpreted = np.zeros(dispatch_control.DC_WIDTH, dtype=np.int64)
    compiled = np.zeros(dispatch_control.DC_WIDTH, dtype=np.int64)
    granted = 0
    for _ in range(600):
        allowed = rng.choice((0, 1, 1, 1))
        epoch = rng.randrange(0, 4)
        until = rng.choice((0, 10, 1_000))
        gates = rng.choice(
            (
                dispatch_control.DG_ALL,
                dispatch_control.DG_NEW,
                dispatch_control.DG_CANCEL,
                -1,
                rng.randrange(0, 1 << 26),
            )
        )
        plain.dispatch_control.publish_dispatch_control(interpreted, allowed, epoch, until, gates)
        dispatch_control.publish_dispatch_control(compiled, allowed, epoch, until, gates)
        np.testing.assert_array_equal(interpreted, compiled)
        for check_epoch in range(4):
            for now in (-1, 0, 9, 10, 999):
                for required in (dispatch_control.DG_NEW, dispatch_control.DG_CANCEL, 5):
                    got = plain.dispatch_control.dispatch_control_allows(interpreted, check_epoch, now, required)
                    assert bool(got) is bool(
                        dispatch_control.dispatch_control_allows(compiled, check_epoch, now, required)
                    )
                    granted += int(bool(got))
    assert granted > 100


def test_reconciliation_flags_exactly_the_symbols_whose_quantities_differ(plain):
    for module in (plain.reconciliation, reconciliation):
        assert not module.has_drift(3, 3)
        assert module.has_drift(3, -3)
        local = np.array([1, 2, 3, 0], dtype=np.int64)
        broker = np.array([1, 0, 3, -4], dtype=np.int64)
        differences = np.full(4, 9, dtype=np.int64)
        assert module.compare_snapshot(local, broker, differences) == 2
        assert differences.tolist() == [0, 1, 0, 1]
        assert module.compare_snapshot(local[:0], broker[:0], differences) == 0
        assert differences.tolist() == [0, 1, 0, 1]


@pytest.mark.parametrize(
    ("intent_type", "opens_risk", "allowed"),
    [(0, True, False), (0, False, True), (1, True, True), (2, False, True)],
)
def test_reduce_only_activation_latches_the_state_and_only_refuses_a_risk_opening_new_order(
    plain, intent_type, opens_risk, allowed
):
    for module in (plain.reconciliation, reconciliation):
        state = np.zeros(2, dtype=np.int64)
        assert bool(module.activate_and_check_reduce_only(state, intent_type, opens_risk)) is allowed
        assert state.tolist() == [1, 0]
        state[0] = 0
        module.assert_reduce_only(state)
        assert state.tolist() == [1, 0]


@pytest.fixture(scope="module")
def plain_intrinsics(compiled_kernels):
    return load_interpreted("_intrinsics", keep=("read_tsc",))._intrinsics


def test_the_cycle_counter_wrapper_returns_the_counter_it_wraps(plain_intrinsics, monkeypatch):
    monkeypatch.setattr(plain_intrinsics, "rdtsc", lambda: 4242)
    assert plain_intrinsics.read_tsc() == 4242
    first = _intrinsics.read_tsc()
    second = _intrinsics.read_tsc()
    assert 0 < first <= second


def strided(values):
    padded = np.zeros(len(values) * 2, dtype=np.int64)
    padded[::2] = values
    return padded[::2]


def test_atomic_max_raises_a_word_returns_the_previous_value_and_never_lowers_it():
    @njit
    def raise_to(array, index, value):
        return _intrinsics.atomic_max(array, index, value)

    words = strided([5, -3, 9])
    assert raise_to(words, np.int32(0), np.int32(8)) == 5
    assert raise_to(words, np.int32(0), np.int32(2)) == 8
    assert raise_to(words, np.int32(1), np.int32(-9)) == -3
    assert raise_to(words, np.int32(2), np.int32(9)) == 9
    assert words.tolist() == [8, -3, 9]


def test_acquire_load_and_release_store_move_whole_words_through_a_strided_view():
    @njit
    def exchange(array, index, value):
        previous = _intrinsics.load_acquire(array, index)
        _intrinsics.store_release(array, index, value)
        return previous

    words = strided([11, 22])
    assert exchange(words, np.int16(1), np.int16(-5)) == 22
    assert words.tolist() == [11, -5]


def test_the_cycle_counter_and_the_spin_hint_compile_to_instructions_that_run():
    @njit
    def stamps():
        first = _intrinsics.rdtsc()
        _intrinsics.cpu_relax()
        return first, _intrinsics.rdtsc()

    first, second = stamps()
    assert 0 < first <= second


def test_the_fences_compile_around_ordinary_stores_without_changing_them():
    @njit
    def fenced(array):
        _intrinsics.fence_release()
        array[0] = 7
        _intrinsics.fence_acquire()
        return array[0]

    words = np.zeros(1, dtype=np.int64)
    assert fenced(words) == 7
    assert words.tolist() == [7]


@pytest.mark.parametrize("name", ["load_acquire", "store_release", "atomic_max"])
@pytest.mark.parametrize("array", [np.zeros(2, dtype=np.float64), np.zeros((2, 2), dtype=np.int64)])
def test_the_memory_intrinsics_refuse_anything_but_a_flat_int64_array(name, array):
    intrinsic = getattr(_intrinsics, name)
    calls = {
        "load_acquire": lambda a: intrinsic(a, 0),
        "store_release": lambda a: intrinsic(a, 0, 1),
        "atomic_max": lambda a: intrinsic(a, 0, 1),
    }
    compiled = njit(calls[name])
    with pytest.raises(TypingError):
        compiled(array)
