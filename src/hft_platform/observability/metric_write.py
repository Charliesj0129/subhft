"""Isolate individual observations from execution decisions and recovery."""

from __future__ import annotations

import time
from types import TracebackType

from structlog import get_logger

logger = get_logger("observability.metric_write")


class _MetricWrite:
    """Reusable scope for a single synchronous collector write, never business logic."""

    __slots__ = ("_next_report_ns",)

    def __init__(self) -> None:
        self._next_report_ns = 0

    def __enter__(self) -> None:
        return None

    def __exit__(
        self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None
    ) -> bool:
        if not isinstance(error, Exception):
            return False
        now = time.monotonic_ns()
        if now >= self._next_report_ns:
            self._next_report_ns = now + 60_000_000_000
            logger.error("metric_write_failed", error_type=type(error).__name__)
        return True


metric_write = _MetricWrite()
