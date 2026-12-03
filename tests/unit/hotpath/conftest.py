"""Shared fixtures for the compiled hot-path tests."""

from __future__ import annotations

import pytest


@pytest.fixture(scope="session")
def compiled_kernels() -> None:
    """Compile every kernel once, outside the per-test timeout.

    A cold numba build takes over a minute. Tests that use this fixture also set
    timeout(func_only=True), so the build is not charged to the first test.
    """
    from tests.unit.hotpath._r47_lockstep import warm_kernels  # noqa: PLC0415 - keep collection free of heavy imports

    warm_kernels()
