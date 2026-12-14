"""The reduction probe distinguishes nested arithmetic and comparisons."""

import importlib
from pathlib import Path

import pytest


def test_reduction_probe_mutates_only_one_nested_operator(monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts/roadmap"))
    probe = importlib.import_module("unit10_reduction_mutation_probe")
    source = "class RiskValidator:\n    def reduces_position(self, x):\n        return x + 1 < 10\n"
    targets = [target for target, _ in probe.candidates(source)]
    assert len(targets) == 2
    values = []
    for target in targets:
        namespace: dict = {}
        exec(compile(probe.mutate(source, target), "<mutant>", "exec"), namespace)
        predicate = namespace["RiskValidator"]().reduces_position
        values.append((predicate(9), predicate(10)))
    assert sorted(values) == [(True, False), (True, True)]
    with pytest.raises(ValueError, match="unknown mutation target"):
        probe.mutate(source, (999, 0, 0))
