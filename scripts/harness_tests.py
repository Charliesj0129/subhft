"""Print the test files `make harness-check` runs: a core list plus every `tests` entry in scripts/gates.toml.

A gate declares the unit tests that prove it rejects and accepts in its [gate.<target>] entry
(tests = ["tests/unit/test_x.py"]). The Makefile hands this output to pytest, so adding a gate's
tests is an edit to scripts/gates.toml and never to the Makefile recipe.

Output: one repo-relative path per line, sorted, without duplicates. Exit 0 listed; 1 the registry
names a missing or malformed test file, or a gate wired through harness-check lists none (nothing
is printed); 2 usage error or an unreadable registry.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = Path("scripts/gates.toml")
HARNESS_VIA = "harness-check"
CORE_TESTS = (
    "tests/unit/test_harness_reader.py",
    "tests/unit/test_harness_submit.py",
    "tests/unit/test_harness_check.py",
    "tests/unit/test_harness_evidence.py",
    "tests/unit/test_harness_card.py",
    "tests/unit/test_harness_ledger.py",
    "tests/unit/test_harness_snapshot.py",
    "tests/unit/test_agent_hooks.py",
    "tests/unit/test_bash_feedback_hook.py",
    "tests/unit/test_red_line_guard.py",
    "tests/unit/test_gate_registry_contract.py",
    "tests/unit/test_discipline_broker_and_decimal.py",
    "tests/unit/test_harness_level.py",
)

Registry = Mapping[str, Mapping[str, object]]


def load_registry(root: Path) -> Registry:
    gates: Registry = tomllib.loads((root / REGISTRY_PATH).read_text(encoding="utf-8"))["gate"]
    return gates


def _is_test_file(root: Path, name: str) -> bool:
    rel = Path(name)
    return rel.parts[:1] == ("tests",) and ".." not in rel.parts and rel.suffix == ".py" and (root / rel).is_file()


def _tests(entry: Mapping[str, object]) -> list[str] | None:
    tests = entry.get("tests", [])
    if not isinstance(tests, list) or not all(isinstance(name, str) and name for name in tests):
        return None
    return list(tests)


def problems(registry: Registry, root: Path) -> list[str]:
    found = [f"core: {name} is not a file under tests/" for name in CORE_TESTS if not _is_test_file(root, name)]
    for gate, entry in registry.items():
        tests = _tests(entry)
        if tests is None:
            found.append(f"{gate}: tests must be a list of file paths")
            continue
        if entry.get("via") == HARNESS_VIA and not tests:
            found.append(f"{gate}: via = {HARNESS_VIA!r} needs at least one file in tests")
        found.extend(f"{gate}: {name} is not a file under tests/" for name in tests if not _is_test_file(root, name))
    return found


def harness_tests(registry: Registry, root: Path) -> list[str]:
    """The files harness-check runs; raises ValueError listing every problem instead of returning a partial set."""
    found = problems(registry, root)
    if found:
        raise ValueError("\n".join(found))
    declared = {name for entry in registry.values() for name in _tests(entry) or []}
    return sorted({*CORE_TESTS, *declared})


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0]).parse_args(argv)
    try:
        registry = load_registry(ROOT)
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        sys.stderr.write(f"harness_tests: cannot read {REGISTRY_PATH}: {exc!r}\n")
        return 2
    try:
        files = harness_tests(registry, ROOT)
    except ValueError as exc:
        sys.stderr.write(f"harness_tests: {REGISTRY_PATH} does not describe a runnable harness test set:\n{exc}\n")
        return 1
    sys.stdout.write("\n".join(files) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
