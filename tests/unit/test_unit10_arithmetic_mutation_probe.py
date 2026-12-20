"""Arithmetic mutation targets must identify exactly one nested expression."""

import importlib
from pathlib import Path


def test_arithmetic_mutation_distinguishes_nested_products(monkeypatch) -> None:
    root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(root / "scripts/roadmap"))
    probe = importlib.import_module("unit10_arithmetic_mutation_probe")
    source = "class MaxNotionalValidator:\n    def check(self, x):\n        return x * 3 * 5\n"
    targets = probe.mutations(source)
    assert len(targets) == 2
    values = []
    for target in targets:
        namespace: dict = {}
        exec(compile(probe.mutate(source, target), "<mutant>", "exec"), namespace)
        values.append(namespace["MaxNotionalValidator"]().check(2))
    assert sorted(values) == [11, 25]
