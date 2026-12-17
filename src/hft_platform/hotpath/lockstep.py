"""Bounded comparison of Python decisions and kernel pre-risk decisions."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import structlog

from hft_platform.hotpath import r47

logger = structlog.get_logger(__name__)


class LockstepComparator:
    def __init__(self, mismatch: Callable[[str], None], rearm_n: int, capacity: int = 8192) -> None:
        self._mismatch = mismatch
        self.rearm_n = rearm_n
        self.capacity = capacity
        self._lock = threading.Lock()
        self._python: dict[tuple[int, int], tuple[Any, int]] = {}
        self._kernel: dict[tuple[int, int], tuple[list[Any], int]] = {}
        self._complete: dict[tuple[int, int], None] = {}
        self.mismatches = 0
        self.agreeing = 0
        self.matches = 0
        from hft_platform.observability.metrics import MetricsRegistry

        self._metric = MetricsRegistry.get().hotpath_lockstep_mismatches_total

    @property
    def ready(self) -> bool:
        with self._lock:
            return self.agreeing >= self.rearm_n and not self._python and not self._kernel

    def reset(self) -> None:
        with self._lock:
            self._python.clear()
            self._kernel.clear()
            self._complete.clear()
            self.agreeing = 0

    def expected(self, sequence: int, symbol: int, decisions: tuple[Any, ...]) -> None:
        with self._lock:
            key = (sequence, symbol)
            if key in self._python or len(self._python) >= self.capacity:
                self._fail("python_decision_overflow_or_duplicate")
                return
            self._python[key] = (decisions, time.monotonic_ns())

    def consume(self, rows: list[list[int]]) -> None:
        with self._lock:
            for seq, symbol, kind, side, price, qty in rows:
                key = (seq, symbol)
                if key not in self._kernel:
                    if len(self._kernel) >= self.capacity:
                        self._fail("kernel_decision_overflow")
                        return
                    self._kernel[key] = ([], time.monotonic_ns())
                if kind:
                    if len(self._kernel[key][0]) >= 8 or key in self._complete:
                        self._fail("kernel_decision_invalid")
                        return
                    self._kernel[key][0].append((kind, side, price, qty))
                else:
                    if key in self._complete:
                        self._fail("duplicate_kernel_decision_marker")
                        return
                    self._complete[key] = None
            for key in tuple(self._complete):
                expected = self._python.get(key)
                if expected is None:
                    break
                actual = self._kernel.pop(key)[0]
                self._complete.pop(key)
                self._python.pop(key)
                python = self._normalize(expected[0])
                kernel = self._normalize(actual)
                if python != kernel:
                    self._fail(f"decision_mismatch:{key[0]}:{key[1]}", python=python, kernel=kernel)
                    return
                else:
                    self.matches += 1
                    self.agreeing += 1
            now = time.monotonic_ns()
            if any(now - stamp > 1_000_000_000 for _, stamp in self._python.values()) or any(
                now - stamp > 1_000_000_000 for _, stamp in self._kernel.values()
            ):
                self._fail("missing_decision")

    def _fail(self, reason: str, **decisions: list[Any]) -> None:
        self.mismatches += 1
        self._metric.inc()
        self.agreeing = 0
        self._python.clear()
        self._kernel.clear()
        self._complete.clear()
        logger.error("hotpath_lockstep_mismatch", reason=reason, total=self.mismatches, **decisions)
        self._mismatch(reason)

    @staticmethod
    def _normalize(decisions: Any) -> list[Any]:
        new = []
        cancels = set()
        for kind, side, price, qty in decisions:
            if kind in (r47.IBK_CANCEL, r47.IBK_CANCEL_STALE):
                cancels.add((r47.IBK_CANCEL, side, price, qty))
            else:
                new.append((kind, side, price, qty))
        return sorted(new + list(cancels))
