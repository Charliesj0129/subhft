"""Check the synthetic FIFO model and its closed-form oracle against a deque."""

from collections import deque
from itertools import chain, islice

import pytest

from scripts.roadmap import unit04_count_sim
from scripts.roadmap.unit04_count_sim import oracle, simulate


def _reference(count, mode):
    if mode == "duplicates":

        def blocks():
            block = 0
            while True:
                start = (block % 2) * 10_000
                values = range(start, start + 10_000)
                yield from chain(values, reversed(values))
                block += 1

        source = islice(blocks(), count)
    else:

        def blocks():
            block = 0
            while True:
                yield from range(block + 127, block - 1, -1)
                block += 128

        source = islice(blocks(), count)
    queue = deque()
    seen = set()
    accepted = duplicates = checksum = weighted = descending = 0
    previous = None
    for index, timestamp in enumerate(source):
        if mode == "out-of-order":
            if previous is not None and timestamp < previous:
                descending += 1
            previous = timestamp
            identity = timestamp % 16_384
            period = 128
        else:
            identity = timestamp
            period = 20_000
        if identity in seen:
            duplicates += 1
            continue
        if len(queue) == 10_000:
            seen.remove(queue.popleft())
        queue.append(identity)
        seen.add(identity)
        accepted += 1
        checksum += identity
        weighted += (index % period + 1) * identity
    return accepted, duplicates, checksum, weighted, descending


@pytest.mark.parametrize("mode", ["duplicates", "out-of-order"])
@pytest.mark.parametrize("count", [0, 127, 128, 129, 9_999, 10_000, 10_001, 19_999, 20_000, 20_001, 40_001])
def test_count_simulator_matches_independent_deque_at_boundaries(mode, count):
    expected = _reference(count, mode)
    assert oracle(count, mode) == expected
    assert simulate(count, int(mode == "out-of-order")) == (*expected, 0)


def test_count_simulator_detects_duplicate_decision_failure(monkeypatch):
    monkeypatch.setattr(unit04_count_sim, "apply_identity", lambda *_args: True)
    assert simulate.py_func(10_001, 0)[5] == 1
