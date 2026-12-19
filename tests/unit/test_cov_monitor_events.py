"""Edge cases of event detection, labelling and opportunity scoring."""

from __future__ import annotations

import math

import pytest

from hft_platform.monitor import _events as ev
from hft_platform.monitor._types import AlphaState, EventFlag, SymbolState, WatchlistSymbol

NAN = math.nan


def _state(signals=(), **fields) -> SymbolState:
    ss = SymbolState(symbol=WatchlistSymbol(code="TMFC6", name="TMF", product_type="future", alpha_ids=("a",)))
    for index, entry in enumerate(signals):
        alpha_id, signal, *rest = entry if isinstance(entry, tuple) else (f"alpha{index}", entry)
        z_score = rest[0] if rest else 0.0
        disabled = rest[1] if len(rest) > 1 else False
        ss.alpha_states[alpha_id] = AlphaState(alpha_id=alpha_id, signal=signal, z_score=z_score, disabled=disabled)
    for key, value in fields.items():
        setattr(ss, key, value)
    return ss


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        ([], 0),
        ([1.0, 2.0, -1.0], 1),
        ([-1.0, -2.0, 1.0], -1),
        ([1.0, -1.0], 0),
        ([0.0, 0.0], 0),
        ([NAN, NAN, -1.0], -1),
        ([("a", 5.0, 0.0, True), ("b", 5.0, 0.0, True), ("c", -1.0)], -1),
    ],
)
def test_snapshot_prev_derives_agree_direction_from_live_alphas(signals, expected):
    ss = _state(signals, prev_agree_direction=9)

    ev.snapshot_prev(ss)

    assert ss.prev_agree_direction == expected


def test_snapshot_prev_copies_current_values_into_prev_fields():
    ss = _state(
        composite=1.5,
        spread_bps=12.0,
        is_stale=True,
        last_price=210.25,
    )

    ev.snapshot_prev(ss)

    assert (ss.prev_composite, ss.prev_spread_bps, ss.prev_is_stale, ss.prev_poll_price) == (
        1.5,
        12.0,
        True,
        210.25,
    )


def _detect(ss, now_ns=777):
    ev.detect_events(ss, now_ns)
    return ss.event_flags


def test_detect_events_with_no_change_sets_no_flags_and_keeps_last_event():
    ss = _state(composite=0.5, prev_composite=0.5, last_event_ns=42)

    flags = _detect(ss)

    assert flags == EventFlag.NONE
    assert ss.last_event_ns == 42
    assert ss.composite_delta == 0.0
    assert ss.composite_delta_abs == 0.0


@pytest.mark.parametrize(
    ("prev_signals", "signals", "prev_dir", "flag_expected"),
    [
        ([1.0, 2.0], [1.0, 2.0], -1, True),
        ([-1.0, -2.0], [-1.0, -2.0], 1, True),
        ([1.0, 1.0], [1.0, 1.0], 1, False),
        ([1.0, 1.0], [1.0, 1.0], 0, False),
        ([1.0, -1.0], [1.0, -1.0], 1, False),
        ([0.0, 0.0], [0.0, 0.0], 1, False),
        ([NAN, 1.0], [NAN, 1.0], -1, True),
    ],
)
def test_detect_events_agree_flip_requires_a_decisive_opposite_direction(
    prev_signals, signals, prev_dir, flag_expected
):
    ss = _state(signals, prev_agree_direction=prev_dir)

    flags = _detect(ss)

    assert bool(flags & EventFlag.AGREE_FLIP) is flag_expected


def test_detect_events_ignores_disabled_alphas_when_computing_direction():
    ss = _state([("a", 3.0, 0.0, True), ("b", -1.0)], prev_agree_direction=1)

    flags = _detect(ss)

    assert flags & EventFlag.AGREE_FLIP


@pytest.mark.parametrize(
    ("prev", "curr", "flag"),
    [
        (0.5, -0.5, EventFlag.COMPOSITE_CROSS),
        (-0.5, 0.5, EventFlag.COMPOSITE_CROSS),
        (0.5, 1.2, EventFlag.SIGMA_BREAK_UP),
        (1.2, 2.2, EventFlag.SIGMA_BREAK_UP),
        (1.2, 0.5, EventFlag.SIGMA_BREAK_DOWN),
        (2.5, 1.5, EventFlag.SIGMA_BREAK_DOWN),
    ],
)
def test_detect_events_composite_flags(prev, curr, flag):
    ss = _state(composite=curr, prev_composite=prev)

    flags = _detect(ss, now_ns=1234)

    assert flags & flag
    assert ss.last_event_ns == 1234
    assert ss.composite_delta == pytest.approx(curr - prev)
    assert ss.composite_delta_abs == pytest.approx(abs(curr - prev))


def test_detect_events_does_not_cross_from_or_to_zero():
    assert not (_detect(_state(composite=0.5, prev_composite=0.0)) & EventFlag.COMPOSITE_CROSS)
    assert not (_detect(_state(composite=0.0, prev_composite=0.5)) & EventFlag.COMPOSITE_CROSS)


@pytest.mark.parametrize(
    ("prev_spread", "spread", "expected"),
    [
        (10.0, 6.0, EventFlag.SPREAD_CONVERGE),
        (10.0, 16.0, EventFlag.SPREAD_WIDEN),
        (10.0, 10.0, EventFlag.NONE),
        (10.0, 7.0, EventFlag.NONE),
        (10.0, 15.0, EventFlag.NONE),
        (0.0, 10.0, EventFlag.NONE),
        (10.0, 0.0, EventFlag.NONE),
    ],
)
def test_detect_events_spread_ratio_thresholds(prev_spread, spread, expected):
    ss = _state(prev_spread_bps=prev_spread, spread_bps=spread)

    assert _detect(ss) == expected


@pytest.mark.parametrize(
    ("is_stale", "prev_is_stale", "expected"),
    [
        (True, False, EventFlag.STALE_ENTER),
        (False, True, EventFlag.STALE_RESOLVE),
        (True, True, EventFlag.NONE),
        (False, False, EventFlag.NONE),
    ],
)
def test_detect_events_stale_transitions(is_stale, prev_is_stale, expected):
    ss = _state(is_stale=is_stale, prev_is_stale=prev_is_stale)

    assert _detect(ss) == expected


def test_dominant_label_is_blank_without_alphas_or_direction():
    assert ev.dominant_alpha_label(_state([], composite=1.0)) == ""
    assert ev.dominant_alpha_label(_state([1.0, 2.0], composite=0.0)) == ""


def test_dominant_label_is_blank_when_no_alpha_agrees_with_composite():
    ss = _state([-1.0, ("b", NAN), ("c", 2.0, 0.0, True), ("d", 0.0)], composite=1.0)

    assert ev.dominant_alpha_label(ss) == ""


def test_dominant_label_all_when_more_than_two_alphas_agree():
    ss = _state([1.0, 2.0, 3.0, ("dead", -1.0, 0.0, True), ("nan", NAN)], composite=1.0)

    assert ev.dominant_alpha_label(ss) == "all"


def test_dominant_label_lists_top_two_by_abs_z_with_short_names():
    ss = _state(
        [
            ("sqrt_ofi", 1.0, -3.0),
            ("depth_depletion_asym", 1.0, 2.0),
            ("queue_imbalance", 1.0, 1.0),
            ("opposed", -1.0, 9.0),
        ],
        composite=1.0,
    )

    assert ev.dominant_alpha_label(ss) == "sOFI+DA"


def test_dominant_label_with_two_aligned_alphas_never_collapses_to_all():
    ss = _state([("queue_imbalance", -1.0, 1.0), ("microprice_momentum", -2.0, 4.0)], composite=-1.0)

    assert ev.dominant_alpha_label(ss) == "MIC+QUE"


def test_dominant_label_single_aligned_alpha_among_opposed_ones():
    ss = _state([("queue_imbalance", 1.0, 1.0), ("x", -1.0), ("y", -1.0)], composite=1.0)

    assert ev.dominant_alpha_label(ss) == "QUE"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"is_closed": True, "is_stale": True}, -1000.0),
        ({"is_stale": True}, -500.0),
        ({"tick_count": 3}, -100.0),
    ],
)
def test_opportunity_score_penalty_tiers(fields, expected):
    ss = _state([1.0], composite=3.0, tick_count=100)
    for key, value in fields.items():
        setattr(ss, key, value)

    assert ev.compute_opportunity_score(ss, warmup_ticks=64) == expected


def test_opportunity_score_scales_by_agreement_and_spread_penalty():
    ss = _state([1.0, 2.0, -1.0], composite=2.0, tick_count=100, spread_bps=50.0)

    assert ev.compute_opportunity_score(ss, warmup_ticks=64) == pytest.approx(2.0 * (2 / 3) * 0.75)


def test_opportunity_score_spread_penalty_is_capped():
    ss = _state([-1.0, -1.0], composite=-2.0, tick_count=100, spread_bps=500.0)

    assert ev.compute_opportunity_score(ss, warmup_ticks=64) == pytest.approx(2.0 * 1.0 * 0.5)


def test_opportunity_score_ignores_disabled_and_nan_alphas_and_counts_zero_signals():
    ss = _state(
        [("a", 1.0), ("b", 0.0), ("c", NAN), ("d", 1.0, 0.0, True)],
        composite=1.0,
        tick_count=64,
    )

    assert ev.compute_opportunity_score(ss, warmup_ticks=64) == pytest.approx(0.5)


def test_opportunity_score_without_live_alphas_is_zero():
    ss = _state([("a", NAN)], composite=1.0, tick_count=64)

    assert ev.compute_opportunity_score(ss, warmup_ticks=64) == 0.0


@pytest.mark.parametrize(
    ("flag", "fields", "signals", "expected"),
    [
        (EventFlag.COMPOSITE_CROSS, {"composite": 0.4}, [], "crossed 0 ▲"),
        (EventFlag.COMPOSITE_CROSS, {"composite": -0.4}, [], "crossed 0 ▼"),
        (EventFlag.SIGMA_BREAK_UP, {"composite": 1.5}, [], "broke 1σ▲"),
        (EventFlag.SIGMA_BREAK_UP, {"composite": 2.0}, [], "broke 2σ▲"),
        (EventFlag.SIGMA_BREAK_UP, {"composite": -2.5}, [], "broke 2σ▼"),
        (EventFlag.SIGMA_BREAK_UP, {"composite": -1.1}, [], "broke 1σ▼"),
        (EventFlag.SIGMA_BREAK_DOWN, {}, [], "fell below σ"),
        (EventFlag.AGREE_FLIP, {}, [1.0, 1.0, -1.0], "agree flip ▲"),
        (EventFlag.AGREE_FLIP, {}, [-1.0, -1.0, 1.0], "agree flip ▼"),
        (EventFlag.AGREE_FLIP, {}, [1.0, 0.0, NAN], "agree flip ▲"),
        (EventFlag.AGREE_FLIP, {}, [("a", 1.0, 0.0, True), ("b", -1.0)], "agree flip ▼"),
        (EventFlag.AGREE_FLIP, {}, [], "agree flip ▼"),
        (EventFlag.SPREAD_CONVERGE, {}, [], "spread↓"),
        (EventFlag.SPREAD_WIDEN, {}, [], "spread↑"),
        (EventFlag.STALE_ENTER, {}, [], "went stale"),
        (EventFlag.STALE_RESOLVE, {}, [], "back live"),
        (EventFlag.NONE, {}, [], ""),
    ],
)
def test_format_event_label(flag, fields, signals, expected):
    ss = _state(signals, **fields)

    assert ev.format_event_label(flag, ss) == expected


def test_format_event_label_picks_the_most_significant_flag():
    ss = _state(composite=1.0)

    assert ev.format_event_label(EventFlag.STALE_ENTER | EventFlag.SPREAD_WIDEN, ss) == "spread↑"
    assert ev.format_event_label(EventFlag.SPREAD_WIDEN | EventFlag.COMPOSITE_CROSS, ss) == "crossed 0 ▲"
