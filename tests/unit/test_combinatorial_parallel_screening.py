"""Compiled rolling operators and worker processes change the speed of a search and nothing else."""

from __future__ import annotations

import numpy as np
import pytest

from research.combinatorial import operator_library
from research.combinatorial.search_engine import AlphaSearchEngine


def _series(seed: int, n: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    values = np.cumsum(rng.integers(-3, 4, n)) * rng.choice([1.0, 1e-3, 1e9])
    return values + (rng.normal(size=n) if seed % 2 else 0.0)


@pytest.mark.parametrize("name", ["ts_mean", "ts_sum", "ts_rank"])
@pytest.mark.parametrize("seed", range(4))
def test_compiled_operator_is_bit_identical_to_the_python_loop(
    name: str, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not operator_library._NUMBA_ENABLED:
        pytest.skip("numba is not available")
    operator = operator_library.OPERATORS[name]
    special = _series(seed, 300)
    special[[3, 50]] = [np.nan, np.inf]
    inputs = [_series(seed, n) for n in (0, 1, 2, 7, 500)] + [special, np.full(40, -0.0)]
    windows = (-1, 0, 1, 3, 20, 100, 5_000)
    compiled = [operator(x, w).tobytes() for x in inputs for w in windows]
    monkeypatch.setattr(operator_library, "_NUMBA_ENABLED", False)
    assert [operator(x, w).tobytes() for x in inputs for w in windows] == compiled


def _engine(workers: int, n: int = 2_000) -> AlphaSearchEngine:
    features = {f"f{i}": _series(i, n) for i in range(5)}
    pool = {f"p{i}": _series(20 + i, n) for i in range(3)}
    return AlphaSearchEngine(
        features=features, returns=_series(9, n), pool_signals=pool, random_seed=4, workers=workers
    )


@pytest.mark.parametrize("search", ["random", "template", "genetic"])
def test_worker_count_does_not_change_results_order_or_trial_counts(search: str) -> None:
    def _run(workers: int) -> tuple[list[object], dict[str, int]]:
        engine = _engine(workers)
        if search == "random":
            found = engine.random_search(n_trials=40)
        elif search == "template":
            found = engine.template_sweep("rank(ts_sum({x}, {w}))", {"x": ["f0", "f1"], "w": [3, 5, 5]})
        else:
            found = engine.genetic_search(population=8, generations=3)
        return [item.to_dict() for item in found], engine.trial_summary()

    assert _run(3) == _run(1)


def test_a_failing_expression_raises_with_workers_too() -> None:
    with pytest.raises(ValueError, match="Unknown|not found|missing|Unsupported"):
        _engine(2).template_sweep("ts_nothing({x}, 3)", {"x": ["f0", "f1"]})


def test_fewer_than_one_worker_is_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        _engine(0)
