"""Check that the model workload can detect a faulty reference transition."""

import numpy as np

from scripts.roadmap.unit03_simulation import oracle, simulate, step


def test_order_model_matches_oracle_for_all_single_transitions() -> None:
    for state in range(7):
        for event in range(6):
            assert step(state, event) == oracle(state, event)


def test_order_model_detects_corrupted_oracle_during_run() -> None:
    table = np.array([[oracle(s, e) for e in range(6)] for s in range(7)], dtype=np.int64)
    table[0, :] = 6
    errors, _, _ = simulate(1000, 0, table)
    assert errors > 0


def test_order_model_forces_each_timeout_and_race_sequence() -> None:
    table = np.array([[oracle(s, e) for e in range(6)] for s in range(7)], dtype=np.int64)
    timeout_errors, _, timeouts = simulate(1000, 1, table)
    race_errors, _, race_events = simulate(1000, 2, table)
    assert (timeout_errors, timeouts) == (0, 1000)
    assert (race_errors, race_events) == (0, 2000)
