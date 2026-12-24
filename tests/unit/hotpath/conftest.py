"""Shared fixtures for the compiled hot-path tests."""

from __future__ import annotations

import os

import pytest

from tests.unit.hotpath._numba_warm import WarmUpError, ensure_compiled
from tests.unit.hotpath._r47_lockstep import warm_kernels


@pytest.fixture(scope="session")
def compiled_kernels() -> None:
    """Build every kernel once, outside the per-test timeout, then load it into this process.

    A cold numba build takes minutes. Tests that use this fixture also set timeout(func_only=True),
    so neither the build nor the cache load is charged to the first test on a worker. Under xdist
    only one worker's child process compiles; see _numba_warm.
    """
    try:
        ensure_compiled(os.environ.get("PYTEST_XDIST_TESTRUNUID", ""))
    except WarmUpError as exc:
        pytest.fail(str(exc), pytrace=False)
    warm_kernels()
