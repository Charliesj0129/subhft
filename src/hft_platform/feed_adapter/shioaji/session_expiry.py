"""When a broker token runs out relative to the trading sessions.

A Shioaji token lasts 24 hours from login (THESHOW: login 2026-12-27 11:46:34,
"401 Token is expired" 2026-12-28 11:46:40). Renewal means logout and login,
which may only happen while the market is closed, so the question to ask before
an open is not "has a day passed" but "will this token last until that session
closes".
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from hft_platform.feed_adapter.shioaji._config import _env_float

TOKEN_LIFETIME_S = 86400.0
EXPIRY_MARGIN_S = 900.0
_STEP = dt.timedelta(minutes=5)
_SEARCH_LIMIT = dt.timedelta(days=16)


def next_session_end(calendar: Any, now: dt.datetime, *, product_type: str = "future") -> dt.datetime | None:
    """First closed instant after the current or next session, to 5 minutes."""
    ts = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    seen_open = False
    while ts - now <= _SEARCH_LIMIT:
        if calendar.is_trading_hours(ts, product_type=product_type):
            seen_open = True
        elif seen_open:
            return ts
        ts += _STEP
    return None


def expires_before_session_end(login_ts: float, now_s: float, calendar: Any) -> bool:
    """True when a token issued at ``login_ts`` cannot last through the next session."""
    if login_ts <= 0:
        return False
    end = next_session_end(calendar, dt.datetime.fromtimestamp(now_s, tz=calendar._tz))
    if end is None:
        return False
    lifetime_s = _env_float("HFT_SESSION_TOKEN_LIFETIME_S", TOKEN_LIFETIME_S)
    return login_ts + lifetime_s - EXPIRY_MARGIN_S < end.timestamp()
