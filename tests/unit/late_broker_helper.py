"""A broker that answers ``place_order`` only after the adapter's wrapper has timed out.

The wrapper's timeout starts when the call is handed to the broker pool, before a worker thread runs it. On a busy
machine 50 ms can pass first; the guard then stops the call and the adapter reports ``cancelled_before_send``, which is
another case than the one these tests are about. ``call_arrives_first`` keeps the event loop until the broker has the
call, so the timeout cannot win that race.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from hft_platform.order.adapter import OrderAdapter

_ARRIVAL_LIMIT_S = 30.0


class LateBroker:
    def __init__(self, outcome: Any) -> None:
        self.release = threading.Event()
        self.arrived = threading.Semaphore(0)
        self._outcome = outcome

    def __call__(self, *_a: Any, **_kw: Any) -> Any:
        self.arrived.release()
        self.release.wait(timeout=5.0)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


class _Pool:
    """The adapter's own pool; a call that is no cancel is on its way to the broker when ``submit`` returns."""

    def __init__(self, pool: Any, broker: LateBroker) -> None:
        self._pool = pool
        self._broker = broker

    def submit(self, run: Callable[[], None], reject: Callable[[BaseException], None], *, safety: bool = False) -> None:
        self._pool.submit(run, reject, safety=safety)
        if not safety:
            assert self._broker.arrived.acquire(timeout=_ARRIVAL_LIMIT_S), "the call never reached the broker"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)


def call_arrives_first(adapter: OrderAdapter, broker: LateBroker) -> None:
    adapter._broker_pool = _Pool(adapter._get_broker_pool(), broker)
