"""What a closing order of the kernel may still use while HALT or platform reduce-only holds.

Python's rule: a close fits min(strategy closable, account closable), each net of closing orders still
queued, sent, uncertain or partly filled. Only the event loop owns the books that say so (SharedAdmission's
ledger and OrderAdapter's live orders), so CloseLimitFeed computes the room there, in one callback, and
RiskPublisher copies the last answer into the control block on its own thread.

Each answer carries an ack: the last kernel command id the books account for, either reserved in the ledger
or proven never sent. Command ids grow within one stack and reach the loop in ring order, but an aborted one
is settled at once while a dispatched one is settled when its task ends, so the ack stops below the oldest
command still open. The kernel refuses a close while it published a later command than the ack.

Every failure gives no answer. The publisher then stores a room of 0 and the kernel refuses.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from structlog import get_logger

from hft_platform.contracts.strategy import Side
from hft_platform.core import timebase

logger = get_logger("hotpath.close_limits")

_ROOM_ERRORS = (ArithmeticError, AttributeError, LookupError, RuntimeError, TypeError, ValueError)


class CloseLimits(NamedTuple):
    """Signed room per symbol (positive: sells, negative: buys) and the last command it accounts for."""

    taken_mono_ns: int
    ack: int
    rooms: Mapping[str, int]


class CloseLimitFeed:
    """One per hot-path stack. scheduled, settled, settle_through and refresh run on the event loop."""

    __slots__ = (
        "generation",
        "_symbols",
        "_strategy_id",
        "_adapter",
        "_admission",
        "_loop",
        "_open",
        "_seen",
        "_requested",
        "_answer",
    )

    def __init__(
        self,
        symbols: Sequence[str],
        strategy_id: str,
        adapter: Any,
        admission: Callable[[], Any],
        loop: Callable[[], asyncio.AbstractEventLoop | None],
        generation: int = 0,
    ) -> None:
        self.generation = generation
        self._symbols = tuple(symbols)
        self._strategy_id = strategy_id
        self._adapter = adapter
        self._admission = admission
        self._loop = loop
        self._open: set[int] = set()
        self._seen = 0
        self._requested = False
        self._answer: CloseLimits | None = None

    def scheduled(self, cmd_id: int) -> None:
        self._open.add(cmd_id)
        self._seen = max(self._seen, cmd_id)

    def settled(self, cmd_id: int) -> None:
        self._open.discard(cmd_id)
        self._seen = max(self._seen, cmd_id)

    def settle_through(self, cmd_id: int) -> None:
        """Every command up to cmd_id is accounted for: the consumer stopped and its dispatch tasks ended."""
        self._open.clear()
        self._seen = max(self._seen, cmd_id)

    def reduce_only(self) -> bool:
        """Platform reduce-only, from any thread. A controller that does not answer False counts as active."""
        controller = getattr(self._adapter, "platform_degrade_controller", None)
        return controller is not None and getattr(controller, "reduce_only_active", None) is not False

    def read(self, now_mono_ns: int, max_age_ns: int) -> CloseLimits | None:
        """The last answer if it is at most max_age_ns old, and a request for the next one. Any thread."""
        self._request()
        answer = self._answer
        if answer is None or abs(now_mono_ns - answer.taken_mono_ns) > max_age_ns:
            return None
        return answer

    def _request(self) -> None:
        loop = self._loop()
        if loop is None or self._requested:
            return
        self._requested = True
        try:
            loop.call_soon_threadsafe(self.refresh)
        except RuntimeError as exc:
            self._requested = False
            logger.warning("close_limits_loop_unavailable", error=repr(exc))

    def refresh(self) -> None:
        self._requested = False
        taken = timebase.monotonic_ns()
        try:
            admission = self._admission()
            rooms = {symbol: self._room(admission, symbol) for symbol in self._symbols}
        except _ROOM_ERRORS as exc:
            self._answer = None
            logger.error("close_limits_unavailable", error=repr(exc))
            return
        self._answer = CloseLimits(taken, min(self._open) - 1 if self._open else self._seen, rooms)

    def _room(self, admission: Any, symbol: str) -> int:
        sell, buy = (
            min(book.close_room(symbol, self._strategy_id, side) for book in (admission, self._adapter))
            for side in (Side.SELL, Side.BUY)
        )
        return int(sell) if sell > 0 else -int(buy)
