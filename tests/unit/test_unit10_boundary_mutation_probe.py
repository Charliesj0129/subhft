"""Boundary mutants must change equality without reversing the whole condition."""

import importlib
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("operator", "outside", "at_boundary"),
    [("<", 0, 1), ("<=", 0, 1), (">", 2, 1), (">=", 2, 1)],
)
def test_boundary_mutant_flips_only_equality(monkeypatch, operator: str, outside: int, at_boundary: int) -> None:
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "scripts/roadmap"))
    probe = importlib.import_module("unit10_mutation_probe")
    boundary = importlib.import_module("unit10_boundary_mutation_probe")
    monkeypatch.setattr(probe, "OPPOSITES", boundary.BOUNDARIES)
    source = f"class PriceBandValidator:\n    def check(self, x):\n        return x {operator} 1\n"
    targets = probe.mutations(source)
    assert len(targets) == 1
    original: dict = {}
    mutated: dict = {}
    exec(compile(source, "<original>", "exec"), original)
    exec(compile(probe.mutate(source, targets[0]), "<mutant>", "exec"), mutated)
    normal_check = original["PriceBandValidator"]().check
    mutant_check = mutated["PriceBandValidator"]().check
    assert normal_check(outside) == mutant_check(outside)
    assert normal_check(at_boundary) != mutant_check(at_boundary)
