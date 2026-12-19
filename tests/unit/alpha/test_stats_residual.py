from __future__ import annotations

import numpy as np
import pytest

from hft_platform.alpha import stats

_ALTERNATING = np.array([1.0, -1.0, 1.0, -1.0, 1.0, -1.0, 1.0, -1.0])
_PAIRED = np.array([1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0, -1.0])


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        (_ALTERNATING, 1),
        ([_ALTERNATING, _ALTERNATING], 1),
        ([_ALTERNATING, _PAIRED], 2),
        ([_ALTERNATING, np.ones(8)], 1),
        ([np.ones(8)], 1),
        ([[1.0, np.nan, np.nan]], 1),
        ([_ALTERNATING, [np.nan, np.nan, 3.0, np.nan, np.nan, np.nan, np.nan, np.nan], _PAIRED], 2),
    ],
    ids=[
        "one_dim",
        "duplicates",
        "independent",
        "constant_row_dropped",
        "all_constant",
        "too_few_finite",
        "sparse_row",
    ],
)
def test_effective_test_count_counts_independent_signals_and_ignores_unusable_rows(signals, expected):
    assert stats.effective_test_count(signals) == expected


@pytest.mark.parametrize("shape", [(2, 2, 2), (0, 4)])
def test_effective_test_count_rejects_empty_or_non_matrix_input(shape):
    with pytest.raises(ValueError, match="non-empty tests-by-observations matrix"):
        stats.effective_test_count(np.zeros(shape))


def test_cluster_bootstrap_requires_one_cluster_label_per_value():
    with pytest.raises(ValueError, match="identical lengths"):
        stats.cluster_bootstrap_mean([1.0, 2.0, 3.0], ["a", "b"], seed=1)


def test_chunked_ic_of_a_constant_signal_has_no_defined_chunk():
    mean, std, series = stats.chunked_ic(np.ones(40), np.arange(40.0))

    assert (mean, std) == (0.0, 0.0)
    assert series.size == 0


def test_chunked_ic_averages_the_per_chunk_correlations():
    signal = np.tile(np.arange(8.0), 4)
    mean, std, series = stats.chunked_ic(signal, signal * 2.0 + 1.0, buckets=4)

    assert series.tolist() == pytest.approx([1.0, 1.0, 1.0, 1.0])
    assert mean == pytest.approx(1.0)
    assert std == pytest.approx(0.0, abs=1e-12)
