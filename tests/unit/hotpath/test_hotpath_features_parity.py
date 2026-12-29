"""The compiled feature kernels give FeatureEngine's Python path back bit for bit, or hand the symbol to it."""

from __future__ import annotations

import collections
import dataclasses
from typing import Any

import numpy as np
import pytest

from hft_platform.events import BidAskEvent, LOBStatsEvent, MetaData
from hft_platform.feature.compiled import export_state
from hft_platform.feature.engine import QUALITY_FLAG_GAP, QUALITY_FLAG_STATE_RESET, FeatureEngine, _LobKernelState
from hft_platform.feature.profile import FeatureProfile
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.hotpath import features as K
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.lob import lob_apply_one, new_books

PX = 10_000
TS_BASE = 1_800_000_000_000_000_000
SYMBOLS = ["TMFL6", "2330", "TXFL6"]
SETS = ("lob_shared_v1", "lob_shared_v2", "lob_shared_v3")

pytestmark = pytest.mark.timeout(600, func_only=True)


def _pair(feature_set: str, profile: FeatureProfile | None = None) -> tuple[FeatureEngine, FeatureEngine]:
    ref = FeatureEngine(feature_set_id=feature_set, kernel_backend="python", feature_profile=profile)
    new = FeatureEngine(feature_set_id=feature_set, kernel_backend="numba", feature_profile=profile)
    assert (ref.kernel_backend(), new.kernel_backend()) == ("python", "numba")
    return ref, new


def _side(rng: np.random.Generator, top: int, step: int, depth: int) -> list[list[int]]:
    return [[(top + step * k) * PX, int(rng.integers(0, 300))] for k in range(depth)]


def _book(rng: np.random.Generator, mid: int) -> tuple[list[list[int]], list[list[int]], str]:
    half = int(rng.integers(1, 4))
    draw = rng.random()
    nb = na = 5
    shape = "full"
    if draw < 0.06:
        nb, na, shape = int(rng.integers(1, 5)), int(rng.integers(1, 5)), "thin"
    elif draw < 0.08:
        nb, shape = 0, "one_sided"
    elif draw < 0.10:
        na, shape = 0, "one_sided"
    elif draw < 0.11:
        nb = na = 0
        shape = "empty"
    elif draw < 0.13:
        half, shape = -3, "crossed"
    elif draw < 0.15:
        half, shape = 0, "locked"
    return _side(rng, mid - half, -1, nb), _side(rng, mid + half, 1, na), shape


def _event(seq: int, symbol: str, ts: int, bids: Any, asks: Any) -> BidAskEvent:
    return BidAskEvent(
        MetaData(seq=seq, topic="bidask", source_ts=ts, local_ts=ts + 5, tap_seq=seq), symbol, bids, asks
    )


def _array(levels: list[list[int]]) -> np.ndarray:
    return np.array(levels, dtype=np.int64).reshape(-1, 2)


def _same_state(ref: FeatureEngine, new: FeatureEngine, symbol: str) -> None:
    want = ref._lob_kernel_states.get(symbol)
    row = new._compiled.rows.get(symbol)
    got = export_state(row, _LobKernelState()) if row is not None else new._lob_kernel_states.get(symbol)
    if want is None:
        assert got is None
        return
    a, b = dataclasses.asdict(want), dataclasses.asdict(got)
    if ref.feature_set_id() == "lob_shared_v1":
        a.pop("last_tob_change_ns"), b.pop("last_tob_change_ns")
    assert a == b


@pytest.mark.parametrize("feature_set", SETS)
@pytest.mark.parametrize("seed", range(4))
def test_engine_backends_agree_on_random_sequences(feature_set: str, seed: int) -> None:
    rng = np.random.default_rng([seed, 7])
    ref, new = _pair(feature_set)
    lob = LOBEngine()
    seen: collections.Counter[str] = collections.Counter()
    mids = [23_000, 580, 40]
    ts = TS_BASE
    for i in range(9_000):
        s = int(rng.choice(3, p=[0.8, 0.15, 0.05]))
        symbol = SYMBOLS[s]
        action = rng.random()
        if action < 0.12:
            args = (
                symbol,
                mids[s] * PX,
                int(rng.integers(0, 40)),
                int(rng.integers(-1, 2)),
                int(rng.choice([0, 500, 1000, 1500])),
            )
            ref.on_tick(*args), new.on_tick(*args)
            seen["tick"] += 1
            continue
        if action < 0.125:
            ref.mark_gap(symbol), new.mark_gap(symbol)
            seen["gap"] += 1
        elif action < 0.127:
            ref.mark_gap_all(), new.mark_gap_all()
        elif i in (700, 2_500) or (action < 0.1275 and i < 4_000):
            ref.reset_symbol(symbol), new.reset_symbol(symbol)
            seen["reset"] += 1
        elif action < 0.12765 and i < 4_000:
            ref.reset_all(), new.reset_all()
        mids[s] = max(20, mids[s] + int(rng.choice([-40, -1, 0, 0, 1, 40], p=[0.01, 0.2, 0.29, 0.29, 0.2, 0.01])))
        ts += int(rng.integers(0, 300_000_000))
        bids, asks, shape = _book(rng, mids[s])
        late = rng.random() < 0.02
        as_lists = rng.random() < 0.02
        event = _event(
            i - 50 if late else i + 1,
            symbol,
            ts - 10_000_000_000 if late else ts,
            bids if as_lists else _array(bids),
            asks if as_lists else _array(asks),
        )
        stats = lob.process_event(event)
        want = ref.process_lob_update(event, stats, local_ts_ns=ts)
        got = new.process_lob_update(event, stats, local_ts_ns=ts)
        assert got == want, (i, shape)
        if want is not None:
            assert [type(v) for v in got.values] == [type(v) for v in want.values]
        seen[shape] += 1
        seen["dropped"] += want is None
        seen["list"] += as_lists
        seen["warm"] += want is not None and want.warmup_ready_mask == ref._full_warmup_mask
        if i % 50 == 0:
            _same_state(ref, new, symbol)
    for shape in (
        "full",
        "thin",
        "one_sided",
        "empty",
        "crossed",
        "locked",
        "gap",
        "tick",
        "dropped",
        "list",
        "warm",
        "reset",
    ):
        assert seen[shape] > 0, (shape, seen)
    assert new._compiled.rows and not new._lob_kernel_states


@pytest.mark.parametrize("params", [{"ema_window": 21}, {"ofi_enabled": "off"}])
def test_engine_backends_agree_under_a_profile(params: dict[str, Any]) -> None:
    profile = FeatureProfile(profile_id="p", feature_set_id="lob_shared_v3", params=params)
    ref, new = _pair("lob_shared_v3", profile)
    lob = LOBEngine()
    rng = np.random.default_rng(3)
    for i in range(600):
        bids, asks, _ = _book(rng, 500 + int(rng.integers(-3, 4)))
        event = _event(i + 1, "2330", TS_BASE + i * 1_000_000, _array(bids), _array(asks))
        stats = lob.process_event(event)
        assert new.process_lob_update(event, stats) == ref.process_lob_update(event, stats), i


def _odd_events() -> dict[str, tuple[Any, Any]]:
    good = [[500 * PX, 7], [499 * PX, 8]]
    ask = _array([[501 * PX, 3], [502 * PX, 4]])
    huge = _array([[500 * PX, 1 << 40], [499 * PX, 8]])
    frozen = _array(good)
    frozen.setflags(write=False)
    return {
        "float_array": (np.array(good, dtype=np.float64), ask),
        "fortran_order": (np.asfortranarray(_array(good)), ask),
        "read_only": (frozen, ask),
        "huge_quantity": (huge, ask),
        "tuple_side": (tuple(map(tuple, good)), ask),
        "string_quantity": ([[500 * PX, "7"], [499 * PX, "8"]], ask),
    }


@pytest.mark.parametrize("name", sorted(_odd_events()))
def test_input_outside_the_kernel_domain_continues_in_python_with_the_same_numbers(name: str) -> None:
    ref, new = _pair("lob_shared_v3")
    rng = np.random.default_rng(11)
    odd_bids, odd_asks = _odd_events()[name]
    for i in range(300):
        bids, asks, _ = _book(rng, 500)
        event = _event(i + 1, "2330", TS_BASE + i * 1_000_000, _array(bids), _array(asks))
        if i == 150:
            event = _event(i + 1, "2330", TS_BASE + i * 1_000_000, odd_bids, odd_asks)
        stats = LOBStatsEvent("2330", event.meta.source_ts, 0.0, 500 * PX, 501 * PX, 15, 7, normalizer_seq=i + 1)
        assert new.process_lob_update(event, stats) == ref.process_lob_update(event, stats), i
        assert ("2330" in new._compiled.rows) == (i < 150)
    ref.reset_symbol("2330"), new.reset_symbol("2330")
    assert "2330" not in new._lob_kernel_states


def test_a_price_jump_beyond_int64_products_hands_the_symbol_back() -> None:
    ref, new = _pair("lob_shared_v3")
    for i, price in enumerate([10**9, 2 * 10**11, 10**9, 2 * 10**11, 10**9]):
        event = _event(i + 1, "2330", TS_BASE + i, _array([[price, 5]]), _array([[price + PX, 5]]))
        stats = LOBStatsEvent("2330", TS_BASE + i, 0.0, price, price + PX, 5, 5, normalizer_seq=i + 1)
        assert new.process_lob_update(event, stats) == ref.process_lob_update(event, stats)
    assert not new._compiled.rows


def test_stats_without_an_event_use_the_python_path() -> None:
    ref, new = _pair("lob_shared_v3")
    for i in range(5):
        stats = LOBStatsEvent("2330", TS_BASE + i, 0.0, 500 * PX, (501 + i) * PX, 5, 9, normalizer_seq=i + 1)
        assert new.process_lob_stats(stats) == ref.process_lob_stats(stats)


def test_compiled_backend_keeps_the_symbol_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_EXPOSURE_MAX_SYMBOLS", "2")
    ref, new = _pair("lob_shared_v3")
    for i, symbol in enumerate(SYMBOLS):
        ref.on_tick(symbol, PX, 5, 1, 1000), new.on_tick(symbol, PX, 5, 1, 1000)
        event = _event(i + 1, symbol, TS_BASE, _array([[PX, 5]]), _array([[2 * PX, 5]]))
        stats = LOBStatsEvent(symbol, TS_BASE, 0.0, PX, 2 * PX, 5, 5, normalizer_seq=i + 1)
        assert new.process_lob_update(event, stats) == ref.process_lob_update(event, stats)
    assert new._tracked_states() == ref._tracked_states() == 2


def test_backend_is_python_unless_asked_and_env_selects_numba(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_FEATURE_ENGINE_BACKEND", raising=False)
    assert FeatureEngine().kernel_backend() == "python"
    monkeypatch.setenv("HFT_FEATURE_ENGINE_BACKEND", "numba")
    assert FeatureEngine().kernel_backend() == "numba"


@pytest.mark.parametrize("feature_set", SETS)
def test_event_row_kernel_matches_the_python_pipeline(feature_set: str) -> None:
    rng = np.random.default_rng([5, 5])
    ref = FeatureEngine(feature_set_id=feature_set, kernel_backend="python")
    lob = LOBEngine()
    books, imb = new_books(len(SYMBOLS))
    states = K.new_states(len(SYMBOLS))
    warmup = np.array([spec.warmup_min_events for spec in ref._feature_set.features], dtype=np.int64)
    n = len(warmup)
    seen: collections.Counter[int] = collections.Counter()
    mid = 23_000
    ts = TS_BASE
    for i in range(6_000):
        s = int(rng.choice(3, p=[0.9, 0.08, 0.02]))
        symbol = SYMBOLS[s]
        action = rng.random()
        if action < 0.005:
            ref.mark_gap(symbol)
            states[s, K.I_QUALITY_NEXT] |= QUALITY_FLAG_GAP
        elif action < 0.0055:
            ref.reset_symbol(symbol)
            K.feature_reset(states, s, QUALITY_FLAG_STATE_RESET)
        elif action < 0.1:
            volume, direction = int(rng.integers(0, 9)), int(rng.integers(-1, 2))
            ref.on_tick(symbol, mid * PX, volume, direction, 800)
            K.feature_tick(states[s], volume, direction, 800)
        mid += int(rng.integers(-1, 2))
        ts += int(rng.integers(1, 200_000_000))
        bids, asks, _ = _book(rng, mid)
        if i < 3:
            asks = []
        event = _event(i + 1, symbol, ts, _array(bids), _array(asks))
        ev = np.zeros(L.EVENT_WIDTH, dtype=np.int64)
        ev[L.EV_KIND], ev[L.EV_SYM], ev[L.EV_EXCH_TS] = L.KIND_BIDASK, s, ts
        ev[L.EV_N_BID], ev[L.EV_N_ASK] = len(bids), len(asks)
        for j, (p, q) in enumerate(bids):
            ev[L.EV_BID_PX + j], ev[L.EV_BID_QTY + j] = p, q
        for j, (p, q) in enumerate(asks):
            ev[L.EV_ASK_PX + j], ev[L.EV_ASK_QTY + j] = p, q
        want = ref.process_lob_update(event, lob.process_event(event))
        lob_apply_one(books, imb, ev)
        status = int(K.feature_process(states, books, ev, s, n, 2.0 / 9.0, True, warmup))
        seen[status] += 1
        if want is None:
            assert status == K.FEAT_NONE
            continue
        row = states[s]
        assert tuple(row[K.I_VALUES : K.I_VALUES + n].tolist()) == want.values, i
        assert (int(row[K.I_CHANGED]), int(row[K.I_WARM_MASK]), int(row[K.I_QUALITY])) == (
            want.changed_mask,
            want.warmup_ready_mask,
            want.quality_flags,
        ), i
    assert seen[K.FEAT_OK] > 5_000 and seen[K.FEAT_PARTIAL] > 50 and seen[K.FEAT_NONE] > 0


def test_nan_state_is_reset_as_in_the_python_path() -> None:
    ref, new = _pair("lob_shared_v3")
    event = _event(1, "2330", TS_BASE, _array([[PX, 5]]), _array([[2 * PX, 5]]))
    stats = LOBStatsEvent("2330", TS_BASE, 0.0, PX, 2 * PX, 5, 5)
    assert new.process_lob_update(event, stats) == ref.process_lob_update(event, stats)
    ref._lob_kernel_states["2330"].tox_total_vol_ema = float("nan")
    new._compiled.rows["2330"][K.F_BASE :].view(np.float64)[K.F_TOX_TOTAL] = float("nan")
    assert ref.process_lob_update(event, stats) is None
    assert new.process_lob_update(event, stats) is None
    assert not new.has_symbol("2330") and not new._compiled.rows
