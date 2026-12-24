"""Shioaji usage budget, connection check and the market-closed windows that historical tick queries run in.

Shioaji's published limits (sinotrade.github.io/zh/tutor/limit, read 2026-12-21):

- Daily traffic by 30-day API trading volume: futures 0 contracts 500 MB, 1-1,000 TX (or 4,000 MXF) 2 GB, more
  10 GB; stocks 0 / up to NT$100M / more give 500 MB / 2 GB / 10 GB. It resets at 08:00 on each trading day, so a
  weekend has one budget from Friday 08:00 to Monday 08:00. Over the limit, ticks/kbars/snapshots return EMPTY
  values; repeated overages in a day suspend the IP and person_id, which would also cut the trading engine off.
- 50 market-data queries (ticks, kbars, snapshots, credit_enquires, short_stock_sources) per 10 s; during market
  hours ticks are capped at 10 and kbars at 270. Over the count, service pauses one minute.
- 5 connections per person_id; each api.login() is one. 1,000 logins a day.
- api.usage() returns connections, bytes, limit_bytes and remaining_bytes.

So the collector reads limit_bytes instead of assuming 2 GB, keeps a reserve of max(reserve_bytes,
reserve_fraction x limit) for the engine, and before each call requires remaining >= reserve + safety x the
largest cost seen for that kind of call (or a starting estimate). The engine's quote subscriptions use no traffic.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict, deque
from typing import Any, NamedTuple

from .model import TAIPEI

WEEKDAY_WINDOWS = ((dt.time(5, 10), dt.time(7, 50)), (dt.time(13, 50), dt.time(14, 50)))
WEEKEND_START = dt.time(5, 10)
WEEKEND_END = dt.time(7, 50)
COST_HISTORY = 10


class Usage(NamedTuple):
    remaining: int
    limit: int | None
    connections: int | None


def read_usage(raw: Any) -> Usage:
    """api.usage() result to Usage; limit and connections stay None when the SDK does not report them."""

    def field(name: str) -> int | None:
        value = raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)
        return None if value is None else int(value)

    remaining = field("remaining_bytes")
    if remaining is None:
        raise ValueError("usage reply has no remaining_bytes")
    return Usage(remaining, field("limit_bytes"), field("connections"))


class UsageBudget:
    """Decides whether one more call fits under the reserve, learning each kind's cost from usage before/after."""

    def __init__(
        self,
        *,
        reserve_bytes: int,
        reserve_fraction: float = 0.0,
        safety: float = 0.0,
        start_cost: dict[str, int] | None = None,
    ) -> None:
        if not 0.0 <= reserve_fraction < 1.0:
            raise ValueError("reserve_fraction must be in [0, 1)")
        self.reserve_bytes, self.reserve_fraction, self.safety = reserve_bytes, reserve_fraction, safety
        self.start_cost = dict(start_cost or {})
        self._seen: dict[str, deque[int]] = defaultdict(lambda: deque(maxlen=COST_HISTORY))

    def reserve(self, usage: Usage) -> int:
        share = int(self.reserve_fraction * usage.limit) if usage.limit else 0
        return max(self.reserve_bytes, share)

    def expected_cost(self, kind: str) -> int:
        seen = self._seen.get(kind)
        return max(seen) if seen else self.start_cost.get(kind, 0)

    def allows(self, kind: str, usage: Usage) -> bool:
        return usage.remaining >= self.reserve(usage) + int(self.safety * self.expected_cost(kind))

    def record(self, kind: str, before: Usage, after: Usage) -> int:
        cost = max(0, before.remaining - after.remaining)
        self._seen[kind].append(cost)
        return cost


def closed_window_end(now_local: dt.datetime) -> dt.datetime | None:
    """End of the market-closed window ``now_local`` is in, or None when TAIFEX is open or about to open.

    Weekdays 05:10-07:50 (night session over at 05:00, before the 08:00 quota reset and the 08:45 open) and
    13:50-14:50 (day close 13:45, night open 15:00); Saturday from 05:10 and all Sunday until Monday 07:50.
    Exchange holidays are treated as trading days, so a holiday only loses collection time.
    """
    now_local = now_local.astimezone(TAIPEI)
    day, t, wd = now_local.date(), now_local.time(), now_local.weekday()
    if wd == 5 and t < WEEKEND_START:
        return None
    if wd >= 5:
        monday = day + dt.timedelta(days=7 - wd)
        return dt.datetime.combine(monday, WEEKEND_END, tzinfo=TAIPEI)
    for start, end in WEEKDAY_WINDOWS:
        if start <= t < end:
            return dt.datetime.combine(day, end, tzinfo=TAIPEI)
    return None


def check_connections(usage: Usage, max_connections: int) -> str | None:
    """A refusal reason when this session leaves fewer free connections than asked, else None."""
    if usage.connections is None:
        return "usage reply has no connection count"
    if usage.connections > max_connections:
        return f"{usage.connections} connections open including this one, limit for this tool {max_connections}"
    return None
