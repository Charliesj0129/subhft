"""Market data reconnection, rollover, and watchdog logic.

Private module — imported only by ``market_data.py``.
All ``datetime.now()`` calls replaced with ``timebase``-based equivalents.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
from collections.abc import Collection
from typing import Any

from structlog import get_logger

from hft_platform.config._symbols_expansion import TXO_WEEKLY_ROOTS
from hft_platform.core import timebase

from ._md_ingestion import FeedState
from ._md_sharded import ShardedMDPipeline

logger = get_logger("service.market_data")

# Option symbol prefixes excluded from the per-symbol gap watchdog.
# MarketDataService._FEED_GAP_EXCLUDE_PREFIXES is this same tuple. The weekly TXO
# roots (TX1.., TXU..) share no prefix with "TXO", so they are listed too: left
# out, the far weekly strikes would count as stale futures in a night session.
_WATCHDOG_EXCLUDE_PREFIXES: tuple[str, ...] = ("TXO", *TXO_WEEKLY_ROOTS, "MXO", "TEO", "TFO")


def _prefix_gap_threshold(symbol: str, prefix_defaults: dict[str, float]) -> float | None:
    """Longest-prefix lookup of a product-root gap threshold, or None.

    Longest match wins so a more specific root always beats a shorter one that
    happens to be its prefix.
    """
    if not prefix_defaults:
        return None
    best_prefix = ""
    best_value: float | None = None
    for prefix, value in prefix_defaults.items():
        if symbol.startswith(prefix) and len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_value = value
    return best_value


def _calendar_enabled() -> bool:
    return os.getenv("HFT_RECONNECT_USE_CALENDAR", "1").lower() not in {"0", "false", "no", "off"}


def _night_session_owner_traded(day: dt.date) -> bool:
    """Return True if the night session covering *day*'s small hours ever opened.

    A cross-midnight reconnect window (e.g. ``14:55-05:05``) matches both the
    evening leg and the following morning's tail. The tail belongs to a session
    that opened at 15:00 on ``day - 1``, so it is only real when ``day - 1`` was
    a trading day — the same rule as
    ``MarketCalendar._is_futures_night_session``. Without this check the tail
    matches on pure wall-clock and the facade health monitor reconnects for five
    hours into a market that never opened (every Monday, and the first trading
    day after each holiday).

    Fails **open** when the calendar is disabled, unavailable, or raises, so a
    calendar outage can never suppress reconnects during a real session.
    """
    if not _calendar_enabled():
        return True
    try:
        from hft_platform.core.market_calendar import get_calendar

        calendar = get_calendar()
        if not calendar.available:
            return True
        return bool(calendar.is_trading_day(day - dt.timedelta(days=1)))
    except Exception as exc:
        logger.debug("operation_fallback", error=str(exc))
        return True


def _in_night_session_tail(now: dt.datetime, windows: list[str], reconnect_days: Collection[str] = frozenset()) -> bool:
    """True when *now* is in the after-midnight leg of a live night session.

    TAIFEX's night session opens at 15:00 and closes at 05:00 the **next
    calendar day**, so between midnight and 05:00 the wall clock says one day
    and the running session belongs to the one before it. Two guards in
    :meth:`_within_reconnect_window` read the wall-clock day and rejected that
    tail outright, before the hours check -- which already knew how to handle
    it via :func:`_night_session_owner_traded` -- ever ran::

        Taipei local          market   days_until   in reconnect_days
                               open?   _trading
        Fri 23:00              True       0 ok           fri ok      -> allowed
        Sat 00:00              True       2 REJECT       sat MISSING -> refused
        Sat 02:30              True       2 REJECT       sat MISSING -> refused
        Sat 04:59              True       2 REJECT       sat MISSING -> refused
        Sat 05:30              False      2 reject       sat missing -> refused
        Sun 18:00              False      1 ok           sun missing -> refused

    ``days_until_trading`` measures the distance to the **next** session and
    never asks whether one is already running, so it reads Saturday -- five
    live trading hours -- as further from the market than Sunday, which has
    none. The result was a five-hour hole every Friday night in which the feed
    watchdog could not reconnect or resubscribe.

    Only the *tail* is recognised here. The evening leg (``now >= start``) is
    unconditional and is handled by the window loop as before.

    The tail is judged by the day that owns it, so ``reconnect_days`` is checked
    against *yesterday's* weekday. Without that, a disabled owning day would be
    let through, and because :func:`_night_session_owner_traded` fails open, a
    calendar outage would open Sunday's small hours on a Monday-to-Friday set.
    """
    owner_weekday = (now.date() - dt.timedelta(days=1)).strftime("%a").lower()
    if reconnect_days and owner_weekday not in reconnect_days:
        return False
    now_t = now.timetz().replace(tzinfo=None)
    for window in windows:
        try:
            start_str, end_str = window.split("-", 1)
            start = dt.time.fromisoformat(start_str)
            end = dt.time.fromisoformat(end_str)
        except Exception as exc:
            logger.debug("operation_fallback", error=str(exc))
            continue
        if start <= end:
            continue  # not a cross-midnight window; it has no tail
        if now_t <= end and _night_session_owner_traded(now.date()):
            return True
    return False


class MarketDataReconnectMixin:
    """Reconnection / rollover / watchdog methods for ``MarketDataService``."""

    _last_rollover_reconnect_date: dt.date | None
    _last_rollover_seen_date: dt.date | None
    _pending_reconnect_reason: str | None
    _pending_reconnect_gap: float
    _pending_reconnect_since: float | None
    _on_reconnect_callbacks: list[Any]

    # -- rollover / window checks -------------------------------------------

    def _should_rollover_reconnect(self: Any) -> bool:
        tz = getattr(self, "_reconnect_tzinfo", dt.timezone.utc)
        now_dt = dt.datetime.fromtimestamp(timebase.now_s(), tz=tz)
        last_event_dt = dt.datetime.fromtimestamp(
            getattr(self, "last_event_ts", 0.0),
            tz=tz,
        )
        if last_event_dt.date() == now_dt.date():
            return False
        if getattr(self, "_last_rollover_seen_date", None) == now_dt.date():
            return False
        self._last_rollover_seen_date = now_dt.date()
        return True

    def _within_reconnect_window(self: Any) -> bool:
        reconnect_days: set[str] = getattr(self, "reconnect_days", set())
        reconnect_hours: str = getattr(self, "reconnect_hours", "")
        reconnect_hours_2: str = getattr(self, "reconnect_hours_2", "")
        if not reconnect_days and not reconnect_hours and not reconnect_hours_2:
            return True
        tz = getattr(self, "_reconnect_tzinfo", dt.timezone.utc)
        now = dt.datetime.fromtimestamp(timebase.now_s(), tz=tz)
        windows = [w for w in (reconnect_hours, reconnect_hours_2) if w]

        # The after-midnight tail of a night session is the previous day's
        # trading, so neither the calendar distance nor the weekday list may
        # judge it by the wall-clock date. See _in_night_session_tail.
        if _in_night_session_tail(now, windows, reconnect_days):
            return True

        if _calendar_enabled():
            try:
                from hft_platform.core.market_calendar import get_calendar

                calendar = get_calendar()
                if calendar.available and calendar.days_until_trading(now.date()) > 1:
                    return False
            except Exception:
                pass
        weekday = now.strftime("%a").lower()
        if reconnect_days and weekday not in reconnect_days:
            return False

        if not windows:
            return True
        for window in windows:
            try:
                start_str, end_str = window.split("-", 1)
                start = dt.time.fromisoformat(start_str)
                end = dt.time.fromisoformat(end_str)
                now_t = now.timetz().replace(tzinfo=None)
                if start <= end:
                    if start <= now_t <= end:
                        return True
                else:
                    # Cross-midnight window: the evening leg is unconditional, but
                    # the after-midnight tail only counts if the session that owns
                    # it actually opened yesterday.
                    if now_t >= start:
                        return True
                    if now_t <= end and _night_session_owner_traded(now.date()):
                        return True
            except Exception as exc:
                logger.debug("operation_fallback", error=str(exc))
                continue
        return False

    # -- reconnect / resubscribe actions ------------------------------------

    async def _attempt_resubscribe(self: Any, gap: float, reason: str = "heartbeat_gap") -> None:
        if not self._within_reconnect_window():
            return
        now = timebase.now_s()
        if now - getattr(self, "_last_resubscribe_ts", 0.0) < getattr(self, "resubscribe_cooldown_s", 15.0):
            return
        metrics_registry = getattr(self, "metrics_registry", None)
        if metrics_registry:
            if reason == "heartbeat_gap":
                if getattr(self, "_feed_reconnect_gap_metric_child", None) is None:
                    self._feed_reconnect_gap_metric_child = metrics_registry.feed_reconnect_total.labels(result="gap")
                gap_metric_child = self._feed_reconnect_gap_metric_child
                if gap_metric_child is not None:
                    gap_metric_child.inc()
            elif reason == "symbol_gap":
                metrics_registry.feed_reconnect_total.labels(result="symbol_gap").inc()
        self._last_resubscribe_ts = now
        client = getattr(self, "client", None)
        ok = await asyncio.to_thread(client.resubscribe) if client else False
        if ok:
            self._resubscribe_attempts = 0
        else:
            self._resubscribe_attempts += 1
        logger.info("Resubscribe attempt", gap=gap, reason=reason, ok=ok, attempts=self._resubscribe_attempts)

    async def _request_reconnect(self: Any, gap: float, reason: str | None = None) -> None:
        if self._within_reconnect_window():
            await self._trigger_reconnect(gap, reason=reason)
            return
        self._mark_pending_reconnect(gap, reason=reason)

    # ``_trigger_reconnect`` intentionally lives only in ``MarketDataService``
    # (``market_data.py``). A copy used to sit here, shadowed by the class body
    # and therefore dead, and the two had drifted apart in two ways that matter
    # on a reconnect: only the live one drains the stale pre-reconnect
    # raw_queue (DATA-010), and this one skipped the LOB/Feature reset for any
    # client exposing ``get_healthy_feed_gap_s``. A duplicate is where a fix
    # goes to be silently ignored -- the same reasoning that already collapsed
    # ``_within_reconnect_window`` to a single implementation.

    def _apply_post_reconnect_resets(self: Any) -> None:
        """Apply deferred LOB/Feature resets after reconnect (thread-safe on event loop)."""
        if isinstance(getattr(self, "_md_shards", None), ShardedMDPipeline):
            # MD workers own the books: route the reset to them instead of mutating from the loop.
            self._md_shards_reconnect_reset()
            return
        client: Any = getattr(self, "client", None)
        if hasattr(client, "_apply_pending_resets"):
            client._apply_pending_resets()
        elif not hasattr(client, "get_healthy_feed_gap_s"):
            lob = getattr(self, "lob", None)
            if lob is not None and hasattr(lob, "reset_books"):
                lob.reset_books()
            fe = getattr(self, "feature_engine", None)
            if fe is not None and hasattr(fe, "reset_all"):
                fe.reset_all()

    def _mark_pending_reconnect(self: Any, gap: float, reason: str | None = None) -> None:
        reason_label = reason or "heartbeat_gap"
        if getattr(self, "_pending_reconnect_reason", None) != reason_label:
            logger.warning("Reconnect pending (outside window)", gap=gap, reason=reason_label)
        self._pending_reconnect_reason = reason_label
        self._pending_reconnect_gap = gap
        if getattr(self, "_pending_reconnect_since", None) is None:
            self._pending_reconnect_since = timebase.now_s()

    # -- public helpers ------------------------------------------------------

    def register_on_reconnect(self: Any, callback: Any) -> None:
        """Register a callback to invoke after successful reconnect.

        Callbacks receive a single ``reason: str`` argument.  Async
        callables (coroutines) are awaited automatically.
        """
        cbs: list[Any] = getattr(self, "_on_reconnect_callbacks", [])
        if not hasattr(self, "_on_reconnect_callbacks"):
            self._on_reconnect_callbacks = cbs
        cbs.append(callback)

    def within_reconnect_window(self: Any) -> bool:
        """Public hook for supervisors."""
        return self._within_reconnect_window()

    # -- trading hours / grace period ----------------------------------------

    def _is_trading_hours(self: Any) -> bool:
        product_type = os.getenv("HFT_WATCHDOG_PRODUCT_TYPE", "future")
        try:
            from hft_platform.core.market_calendar import get_calendar

            calendar = get_calendar()
            now_dt = dt.datetime.fromtimestamp(timebase.now_s(), tz=calendar._tz)
            in_hours = calendar.is_trading_hours(now_dt, product_type=product_type)
        except Exception:
            now_dt = dt.datetime.fromtimestamp(
                timebase.now_s(),
                tz=dt.timezone(dt.timedelta(hours=8)),
            )
            if now_dt.weekday() >= 5:
                in_hours = False
            else:
                minute = now_dt.hour * 60 + now_dt.minute
                in_hours = (8 * 60 + 45) <= minute <= (13 * 60 + 45)
        metrics_registry = getattr(self, "metrics_registry", None)
        if metrics_registry and hasattr(metrics_registry, "market_trading_hours_active"):
            metrics_registry.market_trading_hours_active.set(1 if in_hours else 0)
        return in_hours

    def _is_market_open_grace_period(self: Any) -> bool:
        """Check if within grace period after market open (C4)."""
        grace_s = getattr(self, "_market_open_grace_s", 0.0)
        if grace_s <= 0:
            return False
        try:
            from hft_platform.core.market_calendar import get_calendar

            calendar = get_calendar()
        except ImportError:
            return False
        try:
            now = dt.datetime.fromtimestamp(timebase.now_s(), tz=calendar._tz)
            if not calendar.is_trading_day(now.date()):
                return False
            open_time = calendar.get_session_open(now.date())
            if open_time is None:
                return False
            elapsed = (now - open_time).total_seconds()
            in_grace = 0 <= elapsed <= grace_s
            metrics_registry = getattr(self, "metrics_registry", None)
            if metrics_registry and hasattr(metrics_registry, "market_open_grace_active"):
                metrics_registry.market_open_grace_active.set(1 if in_grace else 0)
            return in_grace
        except Exception:
            return False

    # -- watchdog helpers ------------------------------------------------------

    def _find_stale_symbols(self: Any, active_snapshot: dict[str, float], now: float) -> list[tuple[str, float, float]]:
        """Return (symbol, gap, threshold) triples exceeding the per-symbol gap threshold.

        Bug #36: previously a single global threshold flagged illiquid stocks
        (2207, 2201) and far-month futures (TXFG6) as stale even though
        sparse trading is normal for them. The per-symbol override map
        (``_symbol_gap_threshold_overrides``) lets ops set higher floors
        for known-low-liquidity symbols without weakening front-month gates.

        Exact overrides key on a full symbol, which rolls every quarter
        (``EXFH6`` → ``EXFJ6``), so a hand-set override silently expires and the
        noise comes back — which is how ~2700 warnings/day for one structurally
        illiquid contract went unfixed. Product-root defaults
        (``_symbol_gap_threshold_prefix_defaults``) survive the roll. Resolution
        order is exact override → longest matching root → equity class default
        → global threshold; an exact override always wins so ops keep the last
        word.

        TSE equities get a class default because their numeric codes give the
        root map nothing to key on, so they stayed on the futures-grade
        threshold and produced essentially all of the engine's warning volume.

        The resolved threshold travels with each hit instead of being
        re-derived by the caller. The warning used to read the global value
        directly, so it reported a threshold that had been applied to none of
        the symbols it named: measured 2026-08-11, **695 of 695** lines printed
        ``6.0`` while flagging gaps judged at 60 s (equities) and 30 s (EXF).
        """
        global_threshold = getattr(self, "_symbol_gap_threshold_s", 6.0)
        if self._is_market_open_grace_period():
            global_threshold = max(global_threshold, getattr(self, "_market_open_grace_gap_threshold_s", 30.0))
        overrides: dict[str, float] = getattr(self, "_symbol_gap_threshold_overrides", {}) or {}
        prefix_defaults: dict[str, float] = getattr(self, "_symbol_gap_threshold_prefix_defaults", {}) or {}
        equity_threshold: float = getattr(self, "_symbol_gap_equity_threshold_s", 60.0)
        stale: list[tuple[str, float, float]] = []
        for symbol, last_ts in active_snapshot.items():
            if any(symbol.startswith(p) for p in _WATCHDOG_EXCLUDE_PREFIXES):
                continue
            threshold = overrides.get(symbol)
            if threshold is None:
                prefix_threshold = _prefix_gap_threshold(symbol, prefix_defaults)
                if prefix_threshold is None and symbol.isdecimal():
                    # TSE equities are numeric codes, so no product root can key
                    # them and they sat on the strict futures threshold. Their
                    # measured p99.9 inter-arrival is 24 s against a 6 s
                    # threshold, which is why they generated essentially the
                    # engine's entire warning volume. Class default, resolved
                    # after an exact override and after any root default.
                    prefix_threshold = equity_threshold
                # ``max`` so the market-open grace period can only ever relax a
                # root default, never tighten one.
                threshold = global_threshold if prefix_threshold is None else max(prefix_threshold, global_threshold)
            gap = now - last_ts
            if gap > threshold:
                stale.append((symbol, gap, threshold))
        return stale

    # -- watchdog loop -------------------------------------------------------

    async def _watchdog_loop(self: Any) -> None:
        """Per-symbol feed gap watchdog."""
        while getattr(self, "running", False):
            await asyncio.sleep(getattr(self, "_watchdog_interval_s", 1.0))

            if getattr(self, "state", None) != FeedState.CONNECTED:
                continue

            if getattr(self, "_symbol_gap_skip_off_hours", True) and not self._is_trading_hours():
                self._symbol_gap_consecutive_hits = 0
                now_s = timebase.now_s()
                interval = getattr(self, "_symbol_gap_off_hours_log_interval_s", 300.0)
                if now_s - getattr(self, "_last_symbol_gap_off_hours_log_ts", 0.0) >= interval:
                    logger.info("Skipping symbol gap watchdog outside trading hours")
                    self._last_symbol_gap_off_hours_log_ts = now_s
                continue

            symbol_last_tick: dict[str, float] = getattr(self, "_symbol_last_tick", {})
            if not symbol_last_tick:
                self._symbol_gap_consecutive_hits = 0
                continue
            try:
                tick_snapshot = dict(symbol_last_tick)
            except RuntimeError:
                continue

            now = time.monotonic()
            lookback = getattr(self, "_symbol_gap_active_lookback_s", 90.0)
            if lookback > 0:
                active_snapshot = {
                    symbol: last_ts for symbol, last_ts in tick_snapshot.items() if (now - last_ts) <= lookback
                }
            else:
                active_snapshot = tick_snapshot
            min_active = getattr(self, "_symbol_gap_min_active_symbols", 24)
            if len(active_snapshot) < min_active:
                self._symbol_gap_consecutive_hits = 0
                continue
            stale_symbols = self._find_stale_symbols(active_snapshot, now)

            if stale_symbols:
                self._symbol_gap_consecutive_hits += 1
                # ``gap>threshold`` per symbol: one line can name symbols in
                # different threshold classes (an equity at 60 s beside an EXF
                # future at 30 s), so a single scalar field cannot describe the
                # bar any of them cleared.
                symbols_str = ", ".join(f"{s}({g:.1f}s>{t:g}s)" for s, g, t in stale_symbols[:5])
                active_count = len(active_snapshot)
                stale_ratio = (len(stale_symbols) / active_count) if active_count > 0 else 0.0
                max_stale_gap = max(g for _, g, _ in stale_symbols)
                hits = self._symbol_gap_consecutive_hits
                if hits == 1 or hits % 10 == 0:
                    logger.warning(
                        "Feed gap detected for symbols",
                        stale_count=len(stale_symbols),
                        active_count=active_count,
                        stale_ratio=round(stale_ratio, 3),
                        symbols=symbols_str,
                        thresholds_s=sorted({t for _, _, t in stale_symbols}),
                        consecutive_cycles=hits,
                    )

                min_stale = getattr(self, "_symbol_gap_min_stale_count", 5)
                ratio_threshold = getattr(self, "_symbol_gap_stale_ratio_threshold", 0.30)
                severe_gap = getattr(self, "_symbol_gap_severe_gap_s", 30.0)
                consec_cycles = getattr(self, "_symbol_gap_consecutive_cycles", 5)
                cooldown = getattr(self, "_symbol_gap_resubscribe_cooldown_s", 120.0)
                if (
                    len(stale_symbols) >= min_stale
                    and stale_ratio >= ratio_threshold
                    and max_stale_gap >= max(severe_gap, getattr(self, "_symbol_gap_threshold_s", 6.0))
                    and hits >= consec_cycles
                    and (timebase.now_s() - getattr(self, "_last_symbol_gap_resubscribe_ts", 0.0)) >= cooldown
                ):
                    self._last_symbol_gap_resubscribe_ts = timebase.now_s()
                    await self._attempt_resubscribe(max_stale_gap, reason="symbol_gap")
            else:
                self._symbol_gap_consecutive_hits = 0

    # -- monitor loop (reconnect portion) ------------------------------------

    async def _run_monitor_reconnect_checks(self: Any, gap: float) -> None:
        """Reconnection checks called from the monitor loop each cycle."""
        tz = getattr(self, "_reconnect_tzinfo", dt.timezone.utc)
        if getattr(self, "_pending_reconnect_reason", None) and self._within_reconnect_window():
            ok = await self._trigger_reconnect(
                getattr(self, "_pending_reconnect_gap", 0.0),
                reason=getattr(self, "_pending_reconnect_reason", None),
            )
            if ok:
                if getattr(self, "_pending_reconnect_reason", None) == "session_rollover":
                    self._last_rollover_reconnect_date = dt.datetime.fromtimestamp(
                        timebase.now_s(),
                        tz=tz,
                    ).date()
                self._pending_reconnect_reason = None
                self._pending_reconnect_gap = 0.0
                self._pending_reconnect_since = None

        state = getattr(self, "state", None)
        if state == FeedState.CONNECTED:
            heartbeat_threshold_s = getattr(self, "heartbeat_threshold_s", 5.0)
            if gap > heartbeat_threshold_s:
                now_s = timebase.now_s()
                skip_off_hours = getattr(self, "_heartbeat_skip_off_hours", True)
                in_trading_hours = self._is_trading_hours() if skip_off_hours else True
                log_cooldown_s = getattr(self, "_heartbeat_log_cooldown_s", 60.0)
                last_log_ts = getattr(self, "_last_heartbeat_missing_log_ts", 0.0)
                if not in_trading_hours:
                    off_hours_interval = getattr(self, "_heartbeat_off_hours_log_interval_s", 300.0)
                    if now_s - getattr(self, "_last_heartbeat_off_hours_log_ts", 0.0) >= off_hours_interval:
                        logger.info("Skipping heartbeat warning outside trading hours", gap=gap)
                        self._last_heartbeat_off_hours_log_ts = now_s
                elif now_s - last_log_ts >= log_cooldown_s:
                    logger.warning("Heartbeat missing", gap=gap)
                    self._last_heartbeat_missing_log_ts = now_s
            resubscribe_gap_s = getattr(self, "resubscribe_gap_s", 15.0)
            if gap > resubscribe_gap_s:
                await self._attempt_resubscribe(gap, reason="heartbeat_gap")
            force_gap = getattr(self, "force_reconnect_gap_s", 300.0)
            reconnect_gap = getattr(self, "reconnect_gap_s", 60.0)
            if gap > force_gap or (gap > reconnect_gap and getattr(self, "_resubscribe_attempts", 0) > 2):
                await self._request_reconnect(gap, reason="heartbeat_gap")
            if self._should_rollover_reconnect():
                await self._request_reconnect(gap, reason="session_rollover")

        if state in {FeedState.DISCONNECTED, FeedState.RECOVERING}:
            await self._request_reconnect(gap, reason="recovering")
