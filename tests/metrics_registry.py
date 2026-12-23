"""The only way tests replace the metrics registry.

Prometheus has one global REGISTRY. Building a MetricsRegistry unregisters the collectors of the one before, so a test that
builds a second one, or saves the old one and puts it back, leaves MetricsRegistry.get() returning an object nobody exports.
A later test in the same worker then fails. Here the registry that get() returns and the one that is exported are always
the same. scripts/check_test_quality_patterns.py rejects the other ways.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from hft_platform.observability.metrics import MetricsRegistry


def reset_metrics() -> None:
    """The next MetricsRegistry.get() builds and exports a new registry. Right before and after a test; never put one back."""
    MetricsRegistry._instance = None


def new_metrics() -> MetricsRegistry:
    """A registry with all values at zero, exported, and returned by MetricsRegistry.get()."""
    reset_metrics()
    return MetricsRegistry.get()


@contextlib.contextmanager
def stand_in_metrics(fake: object | None) -> Iterator[None]:
    """get_metrics() returns `fake` (None: not built yet) inside the block; afterwards the registry is built anew."""
    MetricsRegistry._instance = fake
    try:
        yield
    finally:
        reset_metrics()
