"""Warm-up readiness must remain bit-for-bit equal to the feature specification."""

import pytest

from hft_platform.events import LOBStatsEvent
from hft_platform.feature.engine import QUALITY_FLAG_PARTIAL, QUALITY_FLAG_STATE_RESET, FeatureEngine
from hft_platform.feature.registry import FeatureRegistry, FeatureSet, FeatureSpec, default_feature_registry


@pytest.mark.parametrize("name", ["lob_shared_v1", "lob_shared_v2", "lob_shared_v3"])
def test_every_warmup_count_matches_the_declared_feature_bits(name):
    registry = default_feature_registry()
    engine = FeatureEngine(registry, feature_set_id=name)
    specs = registry.get(name).features
    for count in range(max(spec.warmup_min_events for spec in specs) + 2):
        expected = sum(1 << i for i, spec in enumerate(specs) if count >= spec.warmup_min_events)
        assert engine._compute_warmup_ready_mask(count, "ABC") == expected


@pytest.mark.parametrize("thresholds", [(), (3, 1, 3, 0, 10**9, 1, -1), (1,) * 70])
def test_sparse_duplicate_and_unsorted_thresholds_keep_registry_order(thresholds):
    specs = tuple(FeatureSpec(str(i), "i64", warmup_min_events=t) for i, t in enumerate(thresholds))
    engine = FeatureEngine(FeatureRegistry.from_sets([FeatureSet("custom", 1, specs)]))
    for count in (0, 1, 2, 3, 4, 10**9 - 1, 10**9):
        expected = sum(1 << i for i, threshold in enumerate(thresholds) if count >= threshold)
        assert engine._compute_warmup_ready_mask(count, "ABC") == expected


def test_partial_books_do_not_advance_readiness_and_symbol_resets_are_isolated():
    engine = FeatureEngine(feature_set_id="lob_shared_v1", emit_events=True)

    def update(symbol, ts, ask=101):
        book = LOBStatsEvent(symbol, ts, 0.0, 100, ask, 10, 10, mid_price_x2=100 + ask if ask else 0)
        return engine.process_lob_stats(book)

    first = update("A", 1)
    partial = update("A", 2, ask=0)
    assert partial.quality_flags & QUALITY_FLAG_PARTIAL
    assert partial.warmup_ready_mask == first.warmup_ready_mask
    ready = update("A", 3)
    assert ready.warmup_ready_mask == (1 << len(engine.feature_ids())) - 1
    assert first.warmup_ready_mask != ready.warmup_ready_mask
    assert update("B", 4).warmup_ready_mask == first.warmup_ready_mask
    engine.reset_symbol("A")
    reset = update("A", 5)
    assert reset.quality_flags & QUALITY_FLAG_STATE_RESET
    assert reset.warmup_ready_mask == first.warmup_ready_mask
    assert update("B", 6).warmup_ready_mask == ready.warmup_ready_mask
    engine.reset_all()
    assert update("B", 7).warmup_ready_mask == first.warmup_ready_mask
