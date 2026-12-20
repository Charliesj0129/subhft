"""Single-use prepared SDK sends and broker-free shadow boundary measurement.

Production assembly keeps enforce dispatch refused until the kernel owns pending
admission. Prepared sends are an explicit integration seam, never an arming API.
The loop reserves gates and fill correlation before handing a ticket to the
consumer. The consumer owns each ticket exactly once; loop registration is
confirmed before SDK entry and completion returns to that loop afterwards. A raised SDK call retains pending tracking.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from typing import Any

import numpy as np

from hft_platform.contracts.strategy import IntentType
from hft_platform.hotpath._intrinsics import read_tsc
from hft_platform.hotpath.dispatch_control import DC_ALLOWED, DC_WIDTH, DG_CANCEL, DG_NEW, dispatch_control_allows
from hft_platform.hotpath.layout import CMD_SDK_TSC
from hft_platform.order.command_consumer import DispatchNotSent


class ShadowStampDispatcher:
    """Stamp the would-send boundary and reject immediately; owns no broker reference."""

    __slots__ = ("commands",)
    stamps_boundary = True

    def __init__(self) -> None:
        self.commands = 0

    def dispatch_row(self, _cmd: Any, row: np.ndarray) -> None:
        self.commands += 1
        row[CMD_SDK_TSC] = read_tsc()
        raise DispatchNotSent("shadow boundary: broker dispatch prohibited")

    def __call__(self, _cmd: Any) -> None:
        self.commands += 1
        raise DispatchNotSent("shadow boundary requires a consumer row")


class PreparedKernelSend:
    """Finite single-use ticket; kwargs and pending fill identity are built on the loop."""

    __slots__ = ("cmd", "kwargs", "epoch", "used", "target", "target_key", "cancel_marker")

    def __init__(self, cmd: Any, kwargs: dict[str, Any], epoch: int) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.epoch = epoch
        self.used = False
        self.target = None
        self.target_key = ""
        self.cancel_marker = None


class DirectDispatcher:
    """Call the SDK on the consumer, after a durable owner confirms MARK_SENT.

    mark_sent must synchronously confirm the kernel ledger transition and its
    journal obligation; enqueueing feedback alone is not confirmation. Without
    this owner the production assembly must refuse construction. on_unsent runs
    on the loop and releases pending correlation as well as admission.
    """

    __slots__ = ("_place", "_cancel", "_loop", "_adapter", "_ctl", "_now", "_mark_sent", "_validate", "commands")
    stamps_boundary = True

    def __init__(
        self,
        client: Any,
        adapter: Any,
        loop: asyncio.AbstractEventLoop,
        ctl: np.ndarray,
        now: Callable[[], int],
        mark_sent: Callable[[Any], bool],
        validate: Callable[[Any], bool] | None = None,
    ) -> None:
        if ctl.dtype != np.int64 or ctl.ndim != 1 or ctl.size < DC_WIDTH:
            raise ValueError("dispatch control must be an int64 control array")
        self._place = client.place_order
        self._cancel = getattr(client, "cancel_order", None)
        self._loop = loop
        self._adapter = adapter
        self._ctl = ctl
        self._now = now
        self._validate = validate
        self._mark_sent = mark_sent
        self.commands = 0

    def __call__(self, _ticket: PreparedKernelSend) -> None:
        raise DispatchNotSent("direct dispatch requires a consumer stamp row")

    def _register_before_send(self, ticket: PreparedKernelSend) -> bool:
        try:
            on_loop = asyncio.get_running_loop() is self._loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            return self._adapter.register_kernel_send(ticket) is True
        confirmed: Future[bool] = Future()

        def register() -> None:
            if not confirmed.set_running_or_notify_cancel():
                return
            try:
                confirmed.set_result(self._adapter.register_kernel_send(ticket) is True)
            except BaseException as exc:
                confirmed.set_exception(exc)

        self._loop.call_soon_threadsafe(register)
        try:
            return confirmed.result(timeout=1)
        except TimeoutError:
            confirmed.cancel()
            return False

    def dispatch_row(self, ticket: PreparedKernelSend, row: np.ndarray) -> None:
        if ticket.used:
            raise DispatchNotSent("prepared send already consumed")
        ticket.used = True
        kind = ticket.cmd.intent.intent_type
        cancel = kind == IntentType.CANCEL
        required = DG_CANCEL if cancel else DG_NEW
        send = self._cancel if cancel else self._place
        try:
            if kind not in (IntentType.NEW, IntentType.CANCEL):
                raise DispatchNotSent("unsupported intent type")
            if self._loop.is_closed() or not dispatch_control_allows(self._ctl, ticket.epoch, self._now(), required):
                raise DispatchNotSent("dispatch control stale, refused, or epoch changed")
            if self._validate is None or self._validate(ticket.cmd) is not True:
                raise DispatchNotSent("authoritative gate owner unavailable or refused")
            if not callable(send):
                raise DispatchNotSent("cancel client unavailable" if cancel else "order client unavailable")
            if not self._register_before_send(ticket):
                raise DispatchNotSent("loop correlation registration refused")
            if not dispatch_control_allows(self._ctl, ticket.epoch, self._now(), required):
                raise DispatchNotSent("dispatch control changed during registration")
            if self._validate(ticket.cmd) is not True:
                raise DispatchNotSent("authoritative gate owner revoked during registration")
            if not cancel and self._mark_sent(ticket.cmd) is not True:
                raise DispatchNotSent("pending ledger did not confirm mark_sent")
            if self._validate(ticket.cmd) is not True:
                raise DispatchNotSent("authoritative gate owner revoked during mark_sent")
            if not dispatch_control_allows(self._ctl, ticket.epoch, self._now(), required):
                raise DispatchNotSent("dispatch control changed during mark_sent")
        except Exception as exc:
            try:
                self._loop.call_soon_threadsafe(self._adapter.reject_kernel_unsent, ticket.cmd, ticket)
            except RuntimeError:
                self._ctl[DC_ALLOWED] = 0
            raise DispatchNotSent(str(exc)) from exc
        row[CMD_SDK_TSC] = read_tsc()
        try:
            trade = send(ticket.target) if cancel else send(**ticket.kwargs)
        except BaseException:
            self._loop.call_soon_threadsafe(self._adapter.complete_kernel_send, ticket.cmd, None)
            raise
        self.commands += 1
        self._loop.call_soon_threadsafe(self._adapter.complete_kernel_send, ticket.cmd, trade)


class LoopCancelSide:
    """Expand side cancellation on the loop where live order maps are owned."""

    __slots__ = ("_loop", "_adapter", "_symbols", "_strategy_id")

    def __init__(self, loop: asyncio.AbstractEventLoop, adapter: Any, symbols: Sequence[str], strategy_id: str) -> None:
        self._loop = loop
        self._adapter = adapter
        self._symbols = tuple(symbols)
        self._strategy_id = strategy_id

    def __call__(self, fields: Sequence[int]) -> None:
        from hft_platform.hotpath.layout import CMD_KIND, CMD_SIDE, CMD_SYM, OP_CANCEL_SIDE, OP_CANCEL_SIDE_STALE

        if fields[CMD_KIND] in (OP_CANCEL_SIDE, OP_CANCEL_SIDE_STALE):
            self._loop.call_soon_threadsafe(
                self._adapter.cancel_kernel_side, self._strategy_id, self._symbols[fields[CMD_SYM]], fields[CMD_SIDE]
            )
