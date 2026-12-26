"""Checks on a whole pytest run: state files it left in the checkout, and tests that need a certain order.

The files under ``.state/`` stop trading and suppress fills after a restart, so one that a test leaves behind
changes the next run and the next engine started there. A run that leaves one fails.

``HFT_TEST_SHUFFLE_SEED=<n>`` runs the tests of every file in a random but repeatable order. A test that passes
only after another one has run then fails. ``make test-order-check`` uses it on the safety tests.
"""

from __future__ import annotations

import os
import random
from itertools import groupby
from pathlib import Path

import pytest

STATE_DIR = Path(__file__).resolve().parents[1] / ".state"
SEED_ENV = "HFT_TEST_SHUFFLE_SEED"

_before: dict[str, tuple[int, int]] = {}


def state_files(directory: Path) -> dict[str, tuple[int, int]]:
    """Size and modification time of every file below a directory."""
    found: dict[str, tuple[int, int]] = {}
    for path in directory.rglob("*"):
        if path.is_file():
            stat = path.stat()
            found[str(path.relative_to(directory))] = (stat.st_size, stat.st_mtime_ns)
    return found


def leaked(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    """Files that are new, changed or gone."""
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


def _is_worker(config: pytest.Config) -> bool:
    return hasattr(config, "workerinput")


def remember_state_files(session: pytest.Session) -> None:
    if not _is_worker(session.config):
        _before.clear()
        _before.update(state_files(STATE_DIR))


def report_leaked_state_files(session: pytest.Session, exitstatus: int) -> None:
    if _is_worker(session.config):
        return
    names = leaked(_before, state_files(STATE_DIR))
    if not names:
        return
    print(f"\nERROR: this run wrote or removed state files in {STATE_DIR}: {', '.join(names)}")
    print("A test must send them to its tmp_path: see _isolate_execution_state_paths in tests/conftest.py.")
    if exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def shuffled(items: list[pytest.Item], seed: str) -> list[pytest.Item]:
    """The items in a random order within each file; the same seed gives every xdist worker the same order."""
    ordered: list[pytest.Item] = []
    for name, group in groupby(items, key=lambda item: item.nodeid.partition("::")[0]):
        members = list(group)
        random.Random(f"{seed}:{name}").shuffle(members)
        ordered.extend(members)
    return ordered


def shuffle_items(items: list[pytest.Item]) -> None:
    seed = os.environ.get(SEED_ENV, "")
    if seed:
        items[:] = shuffled(items, seed)
