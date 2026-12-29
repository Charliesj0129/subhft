"""The parity harness reports each kind of divergence, and FeatureEngine treats odd input as documented."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import numpy as np
import pytest

from hft_platform.events import BidAskEvent, LOBStatsEvent, MetaData
from hft_platform.feature import compiled, parity
from hft_platform.feature.engine import FeatureEngine, _top_qty
from hft_platform.feature.registry import default_feature_registry, promoted_indices

PX = 10_000
TS = 1_800_000_000_000_000_000
FEATURE_SET = default_feature_registry().get_default()


def result(**changes):
    values = tuple(range(len(FEATURE_SET.features)))
    return dataclasses.replace(parity.FrameResult("2330", 7, FEATURE_SET.feature_ids, values, 3), **changes)


def shifted(index, by):
    values = list(range(len(FEATURE_SET.features)))
    values[index] += by
    return result(values=tuple(values))


def test_identical_paths_report_ok_and_pass_the_gate():
    report = parity.compare_paths({"a": [result()], "b": [result()]})
    assert report.ok and report.format() == "PARITY OK: 1 frames, paths=['a', 'b']"
    report.raise_if_failed()


def test_one_path_cannot_be_compared():
    with pytest.raises(ValueError, match="two paths"):
        parity.compare_paths({"a": [result()]})


@pytest.mark.parametrize(
    ("candidate", "prefix", "detail"),
    [
        ([], "SCHEMA MISMATCH", "frame count 1 != 0"),
        ([result(feature_ids=("x",))], "SCHEMA MISMATCH", "feature_ids differ"),
        ([result(warmup_ready_mask=1)], "WARMUP/RESET MISMATCH", "0b11 != 0b1"),
    ],
)
def test_a_structural_difference_fails_before_any_value_is_compared(candidate, prefix, detail):
    report = parity.compare_paths({"a": [result()], "b": candidate}, feature_set=FEATURE_SET)
    assert not report.ok and report.first_divergence is None
    assert report.format().startswith(prefix) and detail in report.format()
    with pytest.raises(AssertionError, match=prefix):
        report.raise_if_failed()


def test_a_value_beyond_tolerance_is_reported_with_its_coordinates():
    index = promoted_indices(FEATURE_SET)[0]
    spec = FEATURE_SET.features[index]
    within = shifted(index, int(spec.parity_atol))
    assert parity.compare_paths({"a": [result()], "b": [within]}).ok
    over = shifted(index, int(spec.parity_atol) + 1)
    report = parity.compare_paths({"a": [result()], "b": [over]}, promoted_only=False)
    found = report.first_divergence
    assert (found.index, found.feature_id, found.expected, found.actual) == (
        index,
        spec.feature_id,
        index,
        index + int(spec.parity_atol) + 1,
    )
    assert f"feature_id  = {spec.feature_id} (index {index})" in report.format()


@pytest.mark.parametrize(
    ("candidate", "key"),
    [
        (lambda frames: frames[:-1], "schema_mismatch"),
        (lambda frames: [dataclasses.replace(frames[0], warmup_ready_mask=-1), *frames[1:]], "warmup_mismatch"),
        (
            lambda frames: [
                dataclasses.replace(frames[0], values=tuple(v + 10**12 for v in frames[0].values)),
                *frames[1:],
            ],
            "first_divergence",
        ),
    ],
)
def test_the_self_test_summary_carries_whatever_the_comparison_found(monkeypatch, candidate, key):
    original = parity.run_hftbacktest_shared
    monkeypatch.setattr(parity, "run_hftbacktest_shared", lambda frames: candidate(original(frames)))
    summary = parity.run_self_test()
    assert summary["ok"] is False
    assert key in summary["comparisons"][0]


def test_the_recording_sink_keeps_events_and_ignores_the_absence_of_one():
    sink = parity.RecordingFeatureSink()
    sink.record(None)
    assert sink.frames == []
    engine = FeatureEngine(kernel_backend="python", emit_events=True)
    sink.record(engine.process_lob_update(*update(1, book(5, 7), book(6, 2, up=True))))
    recorded = sink.frames[0]
    assert (recorded.symbol, recorded.timestamp) == ("2330", TS + 1)
    assert recorded.feature_ids == FEATURE_SET.feature_ids and len(recorded.values) == len(recorded.feature_ids)


def book(top, second, *, up=False):
    start, step = (101, 1) if up else (100, -1)
    quantities = [top, second, 3, 2, 1]
    return [[(start + step * i) * PX, q] for i, q in enumerate(quantities)]


def update(seq, bids, asks, symbol="2330", mid_x2=201 * PX):
    event = BidAskEvent(MetaData(seq=seq, source_ts=TS + seq, local_ts=TS + seq), symbol, bids, asks)
    stats = LOBStatsEvent(symbol, TS + seq, 0.0, 100 * PX, 101 * PX, 20, 20, mid_price_x2=mid_x2, normalizer_seq=seq)
    return event, stats


def engine(backend="python", **kwargs):
    return FeatureEngine(feature_set_id="lob_shared_v3", kernel_backend=backend, emit_events=True, **kwargs)


def array(levels):
    return np.array(levels, dtype=np.int64)


def test_list_book_sides_give_the_same_features_as_array_sides():
    arrays, lists = engine(), engine()
    for seq in range(1, 160):
        bids, asks = book(5 + seq % 4, 7 + seq % 5), book(6 + seq % 3, 2 + seq % 7, up=True)
        want = arrays.process_lob_update(*update(seq, array(bids), array(asks)))
        got = lists.process_lob_update(*update(seq, bids, asks))
        assert got.values == want.values, seq
    assert lists._l5_clear_error_count == 0


def test_an_unreadable_depth_level_is_counted_and_logged_for_each_side(monkeypatch):
    logged = []
    monkeypatch.setattr(
        "hft_platform.feature.engine.logger.warning", lambda event, **fields: logged.append(fields["side"])
    )
    subject = engine()
    good_bids, good_asks = book(5, 7), book(6, 2, up=True)
    bad = [good_bids[0], [99 * PX, None], *good_bids[2:]]
    subject.process_lob_update(*update(1, bad, good_asks))
    subject.process_lob_update(*update(2, good_bids, [good_asks[0], [102 * PX, None], *good_asks[2:]]))
    assert subject._l5_clear_error_count == 2 and logged == ["bid", "ask"]


def test_only_the_first_three_and_every_hundredth_depth_error_is_logged(monkeypatch):
    subject = engine()
    seen = []
    monkeypatch.setattr(
        "hft_platform.feature.engine.logger.warning", lambda event, **fields: seen.append(fields["total_errors"])
    )
    for count in range(1, 251):
        subject._l5_clear_error_count = count
        subject._log_l5_clear_error("bid", TypeError("bad level"))
    assert seen == [1, 2, 3, 100, 200]


class Sized:
    def __init__(self, rows):
        self.rows = rows
        self.size = len(rows) * 2

    def __getitem__(self, index):
        return self.rows[index]


@pytest.mark.parametrize(("side", "quantity"), [(Sized([]), 0), (Sized([[100, 9]]), 9), (None, None)])
def test_top_quantity_reads_array_like_sides(side, quantity):
    assert _top_qty(side) == quantity


def test_missing_book_sides_fall_back_to_the_depth_totals_without_going_negative():
    subject = engine()
    event, _ = update(1, book(5, 7), book(6, 2, up=True))
    assert subject._extract_l1_qty(None, 11, -4) == (11, 0)
    event = SimpleNamespace(bids=None, asks=None)
    assert subject._extract_l1_qty(event, 11, -4) == (11, 0)


def test_a_new_symbol_beyond_the_limit_yields_no_values(monkeypatch):
    monkeypatch.setenv("HFT_EXPOSURE_MAX_SYMBOLS", "1")
    subject = engine()
    subject.on_tick("TXFL6", PX, 1, 1, 1000)
    assert subject.process_lob_update(*update(1, book(5, 7), book(6, 2, up=True))) is None
    assert subject._compute_values_none_count == 1
    assert not subject.has_symbol("2330")


def test_a_crossed_book_without_event_emission_updates_the_state_and_returns_nothing():
    subject = FeatureEngine(feature_set_id="lob_shared_v3", kernel_backend="python", emit_events=False)
    subject.process_lob_update(*update(1, book(5, 7), book(6, 2, up=True)))
    values = subject._states["2330"].values
    assert subject.process_lob_update(*update(2, [], [], mid_x2=0)) is None
    state = subject._states["2330"]
    assert (state.values, state.warm_count, state.normalizer_seq) == (values, 1, 2)


def test_an_unsupported_feature_set_stays_on_the_python_backend(monkeypatch):
    monkeypatch.setattr(compiled, "FEATURE_SETS", {})
    subject = engine("numba")
    assert subject.kernel_backend() == "python"
    assert subject.active_profile() is None


def test_a_trade_the_kernel_cannot_hold_moves_the_symbol_to_python_with_the_same_numbers():
    python, numba = engine(), engine("numba")
    for seq in range(1, 40):
        args = update(seq, array(book(5 + seq % 4, 7)), array(book(6, 2 + seq % 3, up=True)))
        assert numba.process_lob_update(*args).values == python.process_lob_update(*args).values
    row = numba._compiled.rows["2330"]
    for subject in (python, numba):
        subject.on_tick("2330", 100 * PX, np.int64(3), 1, 1000)
    assert "2330" not in numba._compiled.rows and "2330" in numba._lob_kernel_states
    state = numba._lob_kernel_states["2330"]
    numba._hand_back("2330", row)
    assert numba._lob_kernel_states["2330"] is state
    want = python._lob_kernel_states["2330"]
    assert (state.tox_signed_vol_ema, state.tox_total_vol_ema, state.tox_tick_count) == (
        want.tox_signed_vol_ema,
        want.tox_total_vol_ema,
        want.tox_tick_count,
    )
