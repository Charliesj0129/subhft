"""A broker session must be renewed before its token can expire inside a trading session.

THESHOW, 2026-12-28: the order facade logged in at Sunday 11:46 and was never
renewed; its 24 h token expired at Monday 11:46, mid day session. Five orders
went to the dead-letter queue and the breaker opened. Only the quote facades
ran a preventive refresh, and that one waited for the token's full lifetime, so
it could not finish before expiry either.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from hft_platform.feed_adapter.shioaji.session_expiry import expires_before_session_end
from hft_platform.order.adapter import OrderAdapter
from hft_platform.services.order_session_warmup import OrderSessionWarmup
from hft_platform.services.system import HFTSystem

TPE = ZoneInfo("Asia/Taipei")


class WeekdayCalendar:
    """TAIFEX hours on weekdays: 08:45-13:45 and 15:00-05:00 the next day."""

    _tz = TPE

    def is_trading_hours(self, ts: dt.datetime, product_type: str | None = None) -> bool:
        clock = ts.time()
        if ts.weekday() < 5 and (dt.time(8, 45) <= clock < dt.time(13, 45) or clock >= dt.time(15)):
            return True
        return clock < dt.time(5) and (ts - dt.timedelta(days=1)).weekday() < 5


def _ts(day: int, hour: int, minute: int = 0) -> float:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=TPE).timestamp()


@pytest.mark.parametrize(
    ("login", "now", "expected"),
    [
        # The incident: token from Sunday 11:46 dies inside Monday's day session.
        (_ts(27, 11, 46), _ts(28, 8, 40), True),
        # Renewed at Monday 08:40: outlives the night session ending Tuesday 05:00.
        (_ts(28, 8, 40), _ts(28, 14, 55), False),
        # Tuesday's day session ends after that token does.
        (_ts(28, 8, 40), _ts(29, 8, 40), True),
        # Token from 14:00 would die during the following day's night session.
        (_ts(28, 14, 0), _ts(29, 14, 55), True),
        # Long expired over a weekend.
        (_ts(25, 8, 40), _ts(28, 8, 40), True),
        # Never logged in: there is no token to renew.
        (0.0, _ts(28, 8, 40), False),
    ],
)
def test_expiry_is_judged_against_the_end_of_the_next_session(login: float, now: float, expected: bool) -> None:
    assert expires_before_session_end(login, now, WeekdayCalendar()) is expected


class _Client:
    def __init__(self, expiring: bool) -> None:
        self.expiring = expiring
        self.events: list[str] = []

    def warm_order_session(self) -> bool:
        self.events.append("probe")
        return True

    def session_expires_before_next_close(self) -> bool:
        return self.expiring


async def _drive(warmup: OrderSessionWarmup, windows: list[tuple[bool, bool]]) -> None:
    done = asyncio.Event()
    pending = list(windows)

    def _source() -> tuple[bool, bool]:
        if pending:
            return pending.pop(0)
        done.set()
        return (True, True)

    warmup._window_source = _source
    task = asyncio.create_task(warmup.run())
    try:
        await asyncio.wait_for(done.wait(), timeout=5.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def _warmup(client: Any, hook: AsyncMock) -> OrderSessionWarmup:
    warmup = OrderSessionWarmup(client, tick_s=0.0, attempts=1, retry_interval_s=0.0, metrics=MagicMock())
    warmup.on_expiring = hook
    return warmup


@pytest.mark.asyncio
async def test_pre_open_window_relogs_an_expiring_order_session_before_probing() -> None:
    client = _Client(expiring=True)

    async def _relogin(reason: str) -> None:
        client.events.append(reason)
        client.expiring = False

    hook = AsyncMock(side_effect=_relogin)

    await _drive(_warmup(client, hook), [(False, True), (False, True)])

    assert client.events == ["order_token_expiring", "probe"]


@pytest.mark.asyncio
async def test_failed_relogin_is_requested_again_on_the_next_tick() -> None:
    hook = AsyncMock()

    await _drive(_warmup(_Client(expiring=True), hook), [(False, True), (False, True)])

    assert hook.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [(True, True), (False, False)])
async def test_no_relogin_outside_the_pre_open_window(window: tuple[bool, bool]) -> None:
    hook = AsyncMock()

    await _drive(_warmup(_Client(expiring=True), hook), [window])

    hook.assert_not_awaited()


def test_expired_token_counts_toward_the_order_session_reconnect() -> None:
    """A 401 is not retried, but it must still make the watchdog relogin."""
    error = RuntimeError("StatusCode: 401, Detail: Token is expired")

    assert OrderAdapter._is_session_establishment_error(error) is True
    assert OrderAdapter._is_transient_error(MagicMock(spec=OrderAdapter), error) is False


def test_system_gives_the_warmup_the_guarded_relogin_for_an_expiring_token() -> None:
    system = MagicMock()
    warmup = _warmup(_Client(expiring=True), AsyncMock())

    HFTSystem._attach_order_session_relogin(system, warmup)

    assert warmup.on_expiring is system._reconnect_order_session
    assert warmup.on_exhausted is system._reconnect_order_session


@pytest.mark.asyncio
async def test_a_successful_relogin_forgets_the_errors_of_the_old_session() -> None:
    """Otherwise the watchdog relogs in again every interval until an order happens to succeed."""
    system = MagicMock()
    system.order_client.reconnect.return_value = True

    assert await HFTSystem._reconnect_order_session(system, "order_session_not_established", 3) == "reconnected"

    system.order_adapter.reset_session_errors.assert_called_once_with()
