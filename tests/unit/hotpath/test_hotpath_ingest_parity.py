"""QuotePacker (broker-thread side of the compiled path) against MarketDataNormalizer.

The kernel must see the same scaled integers the Python path does: prices are float(price) * scale rounded
half-even (x10000 for TAIFEX futures), non-positive levels are dropped and the rest compacted, timestamps follow
the normalizer's future clamp, timezone correction and HFT_TS_MAX_LAG rule. One deliberate difference: a side with
more than five positive levels is refused (counted), where the normalizer would keep all of them.
"""

from __future__ import annotations

import collections
import datetime as dt
import functools
import math
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import hft_platform.feed_adapter.normalizer as normalizer_mod
import hft_platform.hotpath.ingest as ingest_mod
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.ring import SpscRing
from tests.unit.hotpath._r47_lockstep import (
    T0_NS,
    ManualClock,
    clear_engine_env,
    install_clock,
)

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]

CODES = ["TMFL6", "TXFL6"]
PRICE_SCALE = 10_000
SECOND = 1_000_000_000
HOUR = 3600 * SECOND
MAX_LAG_NS = 5 * SECOND
MAX_FUTURE_NS = 5 * SECOND
COVERAGE: collections.Counter[str] = collections.Counter()


def _old_scale_side(prices: Any, volumes: Any, scale: int) -> tuple[int, tuple, tuple] | None:
    px: list[int] = []
    qty: list[int] = []
    for raw_price, volume in zip(prices, volumes, strict=True):
        price = float(raw_price)
        if not math.isfinite(price):
            raise ValueError("non-finite book price")
        if price > 0:
            scaled_price = int(round(price * scale))
            if scaled_price <= 0 or scaled_price > ingest_mod._MAX_EVENT_INT:
                raise ValueError("book price outside int64 range")
            px.append(scaled_price)
            qty.append(normalizer_mod._nonnegative_quantity(volume))
    n = len(px)
    if n > L.MAX_LEVELS:
        return None
    pad = L.MAX_LEVELS - n
    return n, tuple(px) + (0,) * pad, tuple(qty) + (0,) * pad


@pytest.mark.parametrize(
    ("prices", "volumes"),
    [
        ([], []),
        ([Decimal("100.15")], [2]),
        ([Decimal("100.12345"), "100.00005", 0.1, 99, 98], [0, "2", 3.0, 4, 5]),
        ([0, -1, 100, 0, 99, 98, 97, 96, 0], [None, -1, 2, 1.5, 3, 4, 5, 6, None]),
        ([100] * 6, [1] * 6),
        ([100, 0, 99, 0, 98, 97, 96, 0], [1] * 8),
        ([100], []),
        ([], [1]),
        ([float("nan")], [1]),
        ([float("inf")], [1]),
        (["invalid"], [1]),
        ([None], [1]),
        ([1e-100], [1]),
        ([1e30], [1]),
        ([100], [-1]),
        ([100], [1.5]),
        ([100], [None]),
        ([100], [ingest_mod._MAX_EVENT_INT + 1]),
        ([100] * 6 + ["invalid"], [1] * 7),
        ([100] * 6, [1] * 5 + [-1]),
        ([100] * 6, [1] * 7),
    ],
)
def test_scale_side_matches_old_logic_valid_and_malformed_books(prices: Any, volumes: Any) -> None:
    packer = QuotePacker(SpscRing(2, L.EVENT_WIDTH), {"TMFL6": 0}, [PRICE_SCALE])
    try:
        expected = _old_scale_side(prices, volumes, PRICE_SCALE)
    except (TypeError, ValueError, OverflowError) as error:
        with pytest.raises(type(error)) as failure:
            packer._scale_side(prices, volumes, PRICE_SCALE)
        assert str(failure.value) == str(error)
    else:
        actual = packer._scale_side(prices, volumes, PRICE_SCALE)
        if expected is None:
            assert actual is None
        else:
            assert actual is not None
            assert (actual[0], tuple(actual[1]), tuple(actual[2])) == expected
            assert all(isinstance(value, int) for side in actual[1:] for value in side)


def test_scale_side_preserves_previous_book_on_next_call() -> None:
    packer = QuotePacker(SpscRing(2, L.EVENT_WIDTH), {"TMFL6": 0}, [PRICE_SCALE])
    first = packer._scale_side([100.15], [2], PRICE_SCALE)
    second = packer._scale_side([200], [3], PRICE_SCALE)
    assert first is not None and second is not None
    assert tuple(first[1]) == (1001500, 0, 0, 0, 0)
    assert tuple(first[2]) == (2, 0, 0, 0, 0)
    assert tuple(second[1]) == (2000000, 0, 0, 0, 0)
    assert tuple(second[2]) == (3, 0, 0, 0, 0)


@functools.lru_cache(maxsize=1)
def shared_normalizer() -> MarketDataNormalizer:
    """Building a normalizer is slow (metadata load); nothing asserted here depends on its per-instance counters."""
    return MarketDataNormalizer()


class World:
    """The shared normalizer, one packer over a fresh ring, one injected clock (now == T0_NS)."""

    def __init__(self, capacity: int = 1 << 6) -> None:
        self.norm = shared_normalizer()
        self.scales = [int(self.norm._get_scale(c)) for c in CODES]
        self.ring = SpscRing(capacity, L.EVENT_WIDTH)
        self.packer = QuotePacker(self.ring, {c: i for i, c in enumerate(CODES)}, self.scales)

    @property
    def pushed(self) -> int:
        return self.ring.head()

    def row(self, index: int = 0) -> list[int]:
        return [int(x) for x in self.ring.slots[index]]


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clear_engine_env(monkeypatch)
    clk = ManualClock()
    install_clock(monkeypatch, clk)
    for mod in (normalizer_mod, ingest_mod):
        monkeypatch.setattr(mod, "_TS_MAX_LAG_NS", MAX_LAG_NS)
    monkeypatch.setattr(normalizer_mod, "_TS_MAX_FUTURE_NS", MAX_FUTURE_NS)
    return clk


def ns_payload(code: str, ts_ns: int, **fields: Any) -> SimpleNamespace:
    """SDK-shaped payload whose timestamp is an exact epoch-ns int (no float rounding in the oracle)."""
    return SimpleNamespace(code=code, ts=ts_ns, **fields)


def bidask_fields(bids: list[tuple[Any, int]], asks: list[tuple[Any, int]]) -> dict[str, Any]:
    return {
        "bid_price": [Decimal(p) if not isinstance(p, Decimal) else p for p, _ in bids],
        "bid_volume": [q for _, q in bids],
        "ask_price": [Decimal(p) if not isinstance(p, Decimal) else p for p, _ in asks],
        "ask_volume": [q for _, q in asks],
    }


def decode_bidask(row: list[int]) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    nb, na = row[L.EV_N_BID], row[L.EV_N_ASK]
    bids = [(row[L.EV_BID_PX + k], row[L.EV_BID_QTY + k]) for k in range(nb)]
    asks = [(row[L.EV_ASK_PX + k], row[L.EV_ASK_QTY + k]) for k in range(na)]
    return bids, asks


def assert_bidask_row_matches(world: World, payload: Any, index: int = 0) -> list[int]:
    event = world.norm.normalize_bidask(payload)
    assert event is not None
    row = world.row(index)
    bids, asks = decode_bidask(row)
    assert row[L.EV_KIND] == L.KIND_BIDASK
    assert bids == [(int(p), int(q)) for p, q in event.bids.tolist()]
    assert asks == [(int(p), int(q)) for p, q in event.asks.tolist()]
    assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (event.meta.source_ts, event.meta.local_ts)
    return row


def test_bidask_prices_are_x10000_ints_and_equal_the_normalizers(clock: ManualClock) -> None:
    world = World()
    assert world.scales == [PRICE_SCALE, PRICE_SCALE]
    payload = ns_payload(
        "TMFL6",
        clock.wall,
        **bidask_fields(
            [(Decimal("23000"), 3), (Decimal("22999.5"), 7), (Decimal("22999.1234"), 1)],
            [(Decimal("23001"), 2), (Decimal("23001.0001"), 4)],
        ),
    )
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    bids, asks = decode_bidask(row)
    assert bids == [(230_000_000, 3), (229_995_000, 7), (229_991_234, 1)]
    assert asks == [(230_010_000, 2), (230_010_001, 4)]
    assert world.packer.counters.pushed == 1


def test_bidask_zero_and_negative_price_levels_are_dropped_and_the_rest_compacted(clock: ManualClock) -> None:
    world = World()
    payload = ns_payload(
        "TMFL6",
        clock.wall,
        **bidask_fields(
            [(Decimal("23000"), 3), (Decimal("0"), 9), (Decimal("22998"), 5), (Decimal("-1"), 4), (Decimal("0"), 0)],
            [(Decimal("0"), 0)] * 5,
        ),
    )
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    bids, asks = decode_bidask(row)
    assert bids == [(230_000_000, 3), (229_980_000, 5)]
    assert asks == [], "an all-zero side is an empty side, not a zero-priced level"
    assert row[L.EV_BID_PX + 2] == 0 and row[L.EV_BID_QTY + 2] == 0, "unused level slots must be zero padded"


def test_bidask_one_sided_and_empty_books_are_packed_as_such(clock: ManualClock) -> None:
    world = World()
    for i, (bids, asks) in enumerate(
        [([(Decimal("23000"), 3)], []), ([], [(Decimal("23001"), 2)]), ([], [])],
    ):
        payload = ns_payload("TMFL6", clock.wall, **bidask_fields(bids, asks))
        assert world.packer.push_payload(payload), i
        row = assert_bidask_row_matches(world, payload, i)
        assert (row[L.EV_N_BID], row[L.EV_N_ASK]) == (len(bids), len(asks))
    assert world.packer.counters.pushed == 3


def test_bidask_with_more_than_five_positive_levels_is_refused_and_counted_by_both_paths(
    clock: ManualClock,
) -> None:
    world = World()
    six = [(Decimal(23000 - k), 1) for k in range(6)]
    ok = [(Decimal(23010 + k), 1) for k in range(2)]
    payload = ns_payload("TMFL6", clock.wall, **bidask_fields(six, ok))
    assert world.packer.push_payload(payload) is False
    assert world.packer.counters.too_many_levels == 1
    assert world.packer.counters.pushed == 0 and world.pushed == 0, "a refused book must not touch the ring"
    event = world.norm.normalize_bidask(payload)
    assert event is None
    assert world.packer.push_payload(ns_payload("TMFL6", clock.wall, **bidask_fields(ok, six))) is False
    assert world.packer.counters.too_many_levels == 2
    assert world.pushed == 0


def test_bidask_zero_priced_padding_beyond_five_levels_is_not_counted_as_levels(clock: ManualClock) -> None:
    world = World()
    bids = [(Decimal(23000 - k), 1) for k in range(5)] + [(Decimal(0), 0)] * 3
    payload = ns_payload("TMFL6", clock.wall, **bidask_fields(bids, [(Decimal(23010), 2)]))
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    assert row[L.EV_N_BID] == 5
    assert world.packer.counters.too_many_levels == 0


def test_tick_price_and_volume_equal_the_normalizers_and_missing_volume_is_zero(clock: ManualClock) -> None:
    world = World()
    for i, (close, volume) in enumerate(
        [(Decimal("23000"), 3), (Decimal("23000.5"), 0), (Decimal("22999.99995"), None)]
    ):
        payload = ns_payload("TMFL6", clock.wall, close=close, volume=volume)
        assert world.packer.push_payload(payload), i
        event = world.norm.normalize_tick(payload)
        row = world.row(i)
        assert row[L.EV_KIND] == L.KIND_TICK
        assert (row[L.EV_LAST_PX], row[L.EV_LAST_QTY]) == (event.price, event.volume)
        assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (event.meta.source_ts, event.meta.local_ts)
    assert world.row(0)[L.EV_LAST_PX] == 230_000_000
    assert world.row(2)[L.EV_LAST_QTY] == 0


@pytest.mark.parametrize("close", [None, 0, Decimal("0"), Decimal("-5")])
def test_tick_with_missing_or_nonpositive_price_is_refused_and_counted_like_the_normalizer(
    clock: ManualClock, close: Any
) -> None:
    world = World()
    payload = ns_payload("TMFL6", clock.wall, close=close, volume=1)
    assert world.norm.normalize_tick(payload) is None
    assert world.packer.push_payload(payload) is False
    assert world.packer.counters.bad_price == 1
    assert world.pushed == 0


@pytest.mark.parametrize("code", ["ZZZZ9", "", None])
def test_unknown_or_missing_symbol_is_refused_and_counted(clock: ManualClock, code: Any) -> None:
    world = World()
    payload = ns_payload(code, clock.wall, **bidask_fields([(Decimal(23000), 1)], [(Decimal(23001), 1)]))
    assert world.packer.push_payload(payload) is False
    assert world.packer.counters.unknown_symbol == 1
    assert world.pushed == 0


def test_full_ring_refuses_the_event_counts_it_and_keeps_the_oldest_slot(clock: ManualClock) -> None:
    world = World(capacity=4)
    for i in range(4):
        payload = ns_payload("TMFL6", clock.wall, **bidask_fields([(Decimal(23000 + i), 1)], [(Decimal(23010), 1)]))
        assert world.packer.push_payload(payload), i
    oldest = world.row(0)
    overflow = ns_payload("TMFL6", clock.wall, **bidask_fields([(Decimal(29999), 9)], [(Decimal(30000), 9)]))
    assert world.packer.push_payload(overflow) is False
    assert world.packer.counters.ring_full == 1
    assert world.packer.counters.pushed == 4
    assert world.row(0) == oldest
    assert world.pushed == 4


@pytest.mark.parametrize("width", [L.FB_WIDTH, L.EVENT_WIDTH - 1])
def test_packer_refuses_a_ring_whose_row_width_is_not_an_event_row(width: int) -> None:
    with pytest.raises(ValueError, match="event ring width"):
        QuotePacker(SpscRing(8, width), {"TMFL6": 0}, [PRICE_SCALE])


NOW = T0_NS


@pytest.mark.parametrize(
    ("label", "exch_offset_ns", "want_exch_offset_ns", "want_local_offset_ns"),
    [
        ("equal_to_now", 0, 0, 0),
        ("one_ms_old", -1_000_000, -1_000_000, 0),
        ("inside_future_tolerance", 1 * SECOND, 1 * SECOND, 1 * SECOND),
        ("beyond_future_tolerance_clamped_to_now", 10 * SECOND, 0, 0),
        ("taipei_clock_stamped_as_utc_is_corrected", 8 * HOUR, 0, 0),
        ("inside_lag_cap", -4 * SECOND, -4 * SECOND, 0),
        ("beyond_lag_cap_local_pulled_back", -6 * SECOND, -6 * SECOND, -1 * SECOND),
        ("very_old_local_pulled_back_to_cap", -3600 * SECOND, -3600 * SECOND, -3600 * SECOND + MAX_LAG_NS),
    ],
)
def test_bidask_timestamp_rules_match_the_normalizer_and_the_documented_values(
    clock: ManualClock, label: str, exch_offset_ns: int, want_exch_offset_ns: int, want_local_offset_ns: int
) -> None:
    world = World()
    payload = ns_payload("TMFL6", NOW + exch_offset_ns, **bidask_fields([(Decimal(23000), 1)], [(Decimal(23001), 1)]))
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (NOW + want_exch_offset_ns, NOW + want_local_offset_ns), label


def test_zero_timestamp_keeps_exch_ts_zero_and_stamps_local_with_now(clock: ManualClock) -> None:
    world = World()
    payload = ns_payload("TMFL6", 0, **bidask_fields([(Decimal(23000), 1)], [(Decimal(23001), 1)]))
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (0, NOW)


def test_lag_cap_of_zero_disables_the_local_ts_pullback_in_both_paths(
    clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    for mod in (normalizer_mod, ingest_mod):
        monkeypatch.setattr(mod, "_TS_MAX_LAG_NS", 0)
    world = World()
    payload = ns_payload("TMFL6", NOW - 600 * SECOND, **bidask_fields([(Decimal(23000), 1)], [(Decimal(23001), 1)]))
    assert world.packer.push_payload(payload)
    row = assert_bidask_row_matches(world, payload)
    assert row[L.EV_LOCAL_TS] == NOW


def test_ingest_lag_cap_is_the_same_value_the_normalizer_read_from_the_environment() -> None:
    """ingest copies the cap by value at import; if the two ever read different settings they would diverge silently."""
    assert ingest_mod._TS_MAX_LAG_NS == normalizer_mod._TS_MAX_LAG_NS


def test_naive_and_aware_datetimes_agree_with_the_normalizer(clock: ManualClock) -> None:
    world = World()
    aware = dt.datetime(2026, 11, 25, 1, 0, 0, tzinfo=dt.timezone.utc)
    naive_taipei = dt.datetime(2026, 11, 25, 9, 0, 0)
    seen = []
    for i, stamp in enumerate((aware, naive_taipei)):
        payload = SimpleNamespace(
            code="TMFL6", datetime=stamp, **bidask_fields([(Decimal(23000), 1)], [(Decimal(23001), 1)])
        )
        assert world.packer.push_payload(payload)
        row = assert_bidask_row_matches(world, payload, i)
        seen.append(row[L.EV_EXCH_TS])
    assert seen[0] == seen[1] == NOW, "09:00 Taipei wall time is 01:00Z"


def test_tick_timestamps_follow_the_same_rules_as_bidask(clock: ManualClock) -> None:
    world = World()
    for i, offset in enumerate([10 * SECOND, 8 * HOUR, -6 * SECOND, 0]):
        payload = ns_payload("TMFL6", NOW + offset, close=Decimal(23000), volume=1)
        assert world.packer.push_payload(payload)
        event = world.norm.normalize_tick(payload)
        row = world.row(i)
        assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (event.meta.source_ts, event.meta.local_ts), offset


_price = st.one_of(
    st.just(Decimal(0)),
    st.integers(220_000, 240_000).map(lambda v: Decimal(v) / Decimal(10)),
    st.integers(2_200_000, 2_400_000).map(lambda v: Decimal(v) / Decimal(100)),
)
_levels = st.lists(st.tuples(_price, st.integers(0, 5000)), min_size=0, max_size=8)
_offset = st.one_of(
    st.just(0),
    st.integers(-70, 70).map(lambda s: s * SECOND),
    st.integers(-3, 3).map(lambda s: s * SECOND + 1),
    st.sampled_from(
        [8 * HOUR, -8 * HOUR, 8 * HOUR + 7 * SECOND, 5 * SECOND, 5 * SECOND + 1, -5 * SECOND, -5 * SECOND - 1]
    ),
)


@settings(max_examples=300, deadline=None, derandomize=True, database=None, suppress_health_check=list(HealthCheck))
@given(bids=_levels, asks=_levels, offset=_offset, code=st.sampled_from(CODES))
def _bidask_property(bids: list, asks: list, offset: int, code: str) -> None:
    world = World(capacity=4)
    payload = ns_payload(code, NOW + offset, **bidask_fields(bids, asks))
    event = world.norm.normalize_bidask(payload)
    positive = (sum(1 for p, _ in bids if p > 0), sum(1 for p, _ in asks if p > 0))
    pushed = world.packer.push_payload(payload)
    if max(positive) > L.MAX_LEVELS:
        assert pushed is False and world.packer.counters.too_many_levels == 1 and world.pushed == 0
        COVERAGE["too_many"] += 1
        return
    assert pushed and event is not None
    row = world.row(0)
    got_bids, got_asks = decode_bidask(row)
    assert got_bids == [(int(p), int(q)) for p, q in event.bids.tolist()]
    assert got_asks == [(int(p), int(q)) for p, q in event.asks.tolist()]
    assert (row[L.EV_EXCH_TS], row[L.EV_LOCAL_TS]) == (event.meta.source_ts, event.meta.local_ts), offset
    assert row[L.EV_SYM] == CODES.index(code)
    assert all(px % 1 == 0 for px, _ in got_bids + got_asks)
    COVERAGE["pushed"] += 1
    if any(p == 0 for p, _ in bids + asks):
        COVERAGE["zero_level"] += 1
    if offset > MAX_FUTURE_NS and row[L.EV_EXCH_TS] < NOW + offset:
        COVERAGE["future_corrected"] += 1
    if row[L.EV_LOCAL_TS] < NOW and offset < 0:
        COVERAGE["lag_pullback"] += 1


def test_bidask_rows_equal_the_normalizers_for_arbitrary_levels_and_timestamps(clock: ManualClock) -> None:
    COVERAGE.clear()
    _bidask_property()
    for key in ("pushed", "too_many", "zero_level", "future_corrected", "lag_pullback"):
        assert COVERAGE[key] > 0, (key, dict(COVERAGE))
