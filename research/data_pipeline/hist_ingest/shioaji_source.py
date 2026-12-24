"""Shioaji source: historical ticks (api.ticks) and 1-minute K bars (api.kbars) of the continuous contract <product>R1.

Credentials come from the environment (SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY, as in
feed_adapter/shioaji/session_runtime.py); the session is real, not simulation, like
scripts/backfill_historical_ticks.py. The SDK is imported lazily.

Ticks ``contract_code`` is the front month by the third-Wednesday rule for that trading day (holiday-shifted
settlements are not modelled); a mismatch with today's ``target_code`` is logged. Shioaji kbars keep
``target_code`` at fetch time, so for windows before the latest roll it names today's front month. Timestamp labels: see
model.py. Whether kbars ``end`` is inclusive and whether a kbars day holds the previous night session are unverified.
"""

from __future__ import annotations

import datetime as dt
import functools
import os
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

import structlog

from .model import (
    FAILED,
    PENDING_QUOTA,
    SHIOAJI_KBAR_NS,
    TAIPEI,
    KbarRow,
    SourceError,
    TickRow,
    classify_session,
    front_month_code,
    local_ns_to_utc_ns,
    scale_price,
    weekdays,
)
from .ratelimit import RateLimiter
from .shioaji_budget import Usage, UsageBudget, read_usage
from .store import HistStore, WindowResult, WriterBusyError, locked_ingestion, run_kbar_windows

log = structlog.get_logger("hist_ingest.shioaji")

SOURCE = "shioaji"
KBAR_CHUNK_DAYS = 27  # plus NIGHT_LOOKBACK_DAYS stays within the 30-day kbars limit
MAX_FAILURES = 3


class QuotaError(SourceError):
    """Shioaji refused a query because the data-usage quota is exhausted."""


class ShioajiSource:
    """A logged-in Shioaji ``api`` and one rate limiter (40 calls / 10 s) for ticks and kbars; usage is not limited."""

    def __init__(self, api: Any, *, limiter: RateLimiter | None = None, all_day: Any = None) -> None:
        self.api, self.limiter, self._all_day = api, limiter or RateLimiter(40, 10.0), all_day

    @classmethod
    def connect(cls) -> ShioajiSource:
        key, secret = os.getenv("SHIOAJI_API_KEY"), os.getenv("SHIOAJI_SECRET_KEY")
        if not key or not secret:
            raise SourceError("SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY must be set")
        import shioaji as sj

        api = sj.Shioaji()
        try:
            api.login(api_key=key, secret_key=secret, subscribe_trade=False)
        except Exception as exc:
            raise SourceError(f"shioaji login failed: {type(exc).__name__}") from exc
        return cls(api, all_day=(getattr(sj, "TicksQueryType", None) or sj.constant.TicksQueryType).AllDay)

    def close(self) -> None:
        """Log out: Shioaji allows only 5 concurrent sessions per account."""
        try:
            self.api.logout()
        except Exception as exc:
            log.warning("shioaji_logout_failed", error=type(exc).__name__)

    def remaining_bytes(self) -> int:
        return self.usage().remaining

    def usage(self) -> Usage:
        try:
            return read_usage(self.api.usage())
        except Exception as exc:
            raise SourceError(f"shioaji usage query failed: {type(exc).__name__}") from exc

    def option_contracts(self, root: str) -> list[Any]:
        contracts: Any = getattr(self.api, "Contracts", None) or getattr(self.api, "contracts", None)
        try:
            return list(contracts.Options[root])
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise SourceError(f"option root {root} not found: {type(exc).__name__}") from exc

    def reference_price(self, product: str) -> float | None:
        """Previous reference price of <product>R1 from the contract list (no extra query, no traffic)."""
        try:
            contract, _, _ = self.contract(product)
        except SourceError:
            return None
        value: Any = getattr(contract, "reference", None)
        try:
            price = float(value)
        except (TypeError, ValueError):
            return None
        return price if price > 0 else None

    def contract(self, product: str) -> tuple[Any, str, str]:
        """(contract, query_code, contract_code) for <product>R1; contract_code falls back to the query code."""
        query_code = f"{product}R1"
        contracts = getattr(self.api, "Contracts", None) or getattr(self.api, "contracts", None)
        try:
            contract = contracts.Futures[query_code]
        except (AttributeError, KeyError, IndexError, TypeError) as exc:
            raise SourceError(f"contract {query_code} not found: {type(exc).__name__}") from exc
        return contract, query_code, str(getattr(contract, "target_code", "") or query_code)

    def ticks(self, contract: Any, day: dt.date) -> Any:
        kwargs = {"contract": contract, "date": day.isoformat()}
        if self._all_day is not None:
            kwargs["query_type"] = self._all_day
        return self._query("ticks", self.api.ticks, kwargs)

    def kbars(self, contract: Any, start: dt.date, end: dt.date) -> Any:
        return self._query(
            "kbars", self.api.kbars, {"contract": contract, "start": start.isoformat(), "end": end.isoformat()}
        )

    def _query(self, name: str, fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
        self.limiter.acquire()
        try:
            return fn(**kwargs)
        except Exception as exc:
            kind = QuotaError if "UsageLimit" in type(exc).__name__ else SourceError
            raise kind(f"shioaji {name} failed: {type(exc).__name__}") from exc


def _columns(raw: Any, names: Sequence[str], what: str) -> list[list[Any]]:
    """The ``ts`` column followed by ``names``; every column must be as long as ``ts``."""
    cols = [raw.get(n) if isinstance(raw, dict) else getattr(raw, n, None) for n in ("ts", *names)]
    if any(c is None or isinstance(c, (Mapping, str, bytes, bytearray, set, frozenset)) for c in cols):
        raise SourceError(f"{what} reply has missing or unusable columns")
    try:
        columns: list[list[Any]] = [list(c) for c in cols]
    except TypeError as exc:
        raise SourceError(f"{what} reply has non-iterable columns") from exc
    if any(len(c) != len(columns[0]) for c in columns):
        raise SourceError(f"{what} columns differ in length: {[len(c) for c in columns]}")
    return columns


def convert_ticks(
    raw: Any, product: str, query_code: str, contract_code: str, day: dt.date, ingest_ts: int
) -> list[TickRow]:
    """Shioaji Ticks to rows; seq is the position among ticks sharing one exch_ts, so a refetch that gains or loses a
    tick elsewhere in the day does not shift the keys of the others."""
    cols = _columns(raw, ("close", "volume", "bid_price", "ask_price", "tick_type"), "ticks")
    head = (SOURCE, product, query_code, contract_code)
    try:
        rows = []
        same_ts: Counter[int] = Counter()
        for ts, close, volume, bid, ask, tick_type in zip(*cols, strict=True):
            seq = same_ts[ts]
            same_ts[ts] += 1
            utc = local_ns_to_utc_ns(ts)
            prices = (scale_price(close), int(volume), scale_price(bid), scale_price(ask), int(tick_type))
            rows.append(TickRow(*head, day, classify_session(utc), utc, seq, *prices, ingest_ts))
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise SourceError(f"unusable tick data: {type(exc).__name__}") from exc
    return rows


def convert_kbars(raw: Any, product: str, query_code: str, contract_code: str, ingest_ts: int) -> list[KbarRow]:
    cols = _columns(raw, ("Open", "High", "Low", "Close", "Volume"), "kbars")
    head = (SOURCE, product, query_code, contract_code)
    try:
        rows = []
        for ts, *ohlc, volume in zip(*cols, strict=True):
            utc = local_ns_to_utc_ns(ts) - SHIOAJI_KBAR_NS
            prices = [scale_price(p) for p in ohlc]
            rows.append(KbarRow(*head, 1, classify_session(utc), utc, *prices, int(volume), ingest_ts))
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise SourceError(f"unusable kbar data: {type(exc).__name__}") from exc
    return rows


@locked_ingestion(SOURCE, "ticks")
def ingest_ticks(
    src: ShioajiSource,
    store: HistStore,
    *,
    products: Sequence[str],
    since: dt.date,
    until: dt.date,
    min_remaining_bytes: int,
    max_calls: int,
    force: bool,
    budget: UsageBudget | None = None,
    closed: Callable[[], bool] | None = None,
    stats: Counter[str] | None = None,
) -> Counter[str]:
    """Whole-day ticks per product, newest day first, until done or the call cap, quota budget, a closing market
    window (``closed`` turns False) or failures stop it. Without ``budget`` the floor is ``min_remaining_bytes``."""
    budget = budget or UsageBudget(reserve_bytes=min_remaining_bytes)
    stats = Counter() if stats is None else stats
    for product in products:
        try:
            contract, query_code, code = src.contract(product)
        except SourceError as exc:
            log.error("contract_lookup_failed", product=product, error=str(exc))
            stats["failed_products"] += 1
            continue
        today_code = front_month_code(product, dt.datetime.now(TAIPEI).date())
        if code != query_code and code != today_code:
            log.warning("roll_rule_disagrees_with_target_code", product=product, target_code=code, rule=today_code)
        days = store.pending_days(SOURCE, product, "ticks", weekdays(since, until)[::-1], force=force)
        for day in days:
            code = front_month_code(product, day)
            target = _TickTarget(product, contract, query_code, code, day, "futures_day")
            if _fetch_tick_day(src, store, target, budget=budget, max_calls=max_calls, closed=closed, stats=stats):
                return stats
    return stats


class _TickTarget(NamedTuple):
    product: str
    contract: Any
    query_code: str
    contract_code: str
    day: dt.date
    cost_kind: str


def _fetch_tick_day(
    src: ShioajiSource,
    store: HistStore,
    t: _TickTarget,
    *,
    budget: UsageBudget,
    max_calls: int,
    closed: Callable[[], bool] | None,
    stats: Counter[str],
) -> bool:
    """One whole-day tick call with its watermark; True means the run must stop (cap, quota, window, failures)."""
    mark = functools.partial(store.mark_days, SOURCE, t.product, "ticks", [t.day], contract_code=t.contract_code)
    if stats["calls"] >= max_calls:
        log.warning("tick_call_cap_reached", cap=max_calls)
        stats["call_cap"] += 1
        return True
    if closed is not None and not closed():
        log.warning("tick_window_closing", product=t.product, day=str(t.day))
        stats["window_closed"] += 1
        return True
    before = src.usage()
    if not budget.allows(t.cost_kind, before):
        note = f"usage below reserve {budget.reserve(before)} + expected {budget.expected_cost(t.cost_kind)}"
        mark(PENDING_QUOTA, usage_bytes_after=before.remaining, note=note)
        stats[PENDING_QUOTA] += 1
        return True
    stats["calls"] += 1
    try:
        rows = convert_ticks(
            src.ticks(t.contract, t.day), t.product, t.query_code, t.contract_code, t.day, store.clock_ns()
        )
    except QuotaError as exc:
        mark(PENDING_QUOTA, usage_bytes_after=before.remaining, note=str(exc))
        stats[PENDING_QUOTA] += 1
        return True
    except WriterBusyError:
        raise
    except SourceError as exc:
        mark(FAILED, note=str(exc)[:200])
        stats[FAILED] += 1
        return stats[FAILED] >= MAX_FAILURES
    after = src.usage()
    cost = budget.record(t.cost_kind, before, after)
    log.info("tick_call_usage", product=t.product, day=str(t.day), cost_bytes=cost, remaining=after.remaining)
    if not rows and after.remaining < budget.reserve(after):
        mark(PENDING_QUOTA, usage_bytes_after=after.remaining, note="empty result with usage below reserve")
        stats[PENDING_QUOTA] += 1
        return True
    try:
        stats["rows"] += store.replace_days(
            SOURCE, t.product, "ticks", [t.day], rows, contract_code=t.contract_code, usage_bytes_after=after.remaining
        )
    except WriterBusyError:
        raise
    except SourceError as exc:
        mark(FAILED, note=str(exc)[:200])
        stats[FAILED] += 1
        return stats[FAILED] >= MAX_FAILURES
    stats["done" if rows else "empty"] += 1
    return False


def _delivery_date(contract: Any) -> dt.date | None:
    raw = str(getattr(contract, "delivery_date", "") or "").replace("/", "-")
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def select_option_contracts(
    contracts: Sequence[Any], *, atm: float, today: dt.date, expiries: int, strikes_each_side: int
) -> list[Any]:
    """Calls and puts of the ``2 x strikes_each_side + 1`` strikes nearest ``atm`` for the next ``expiries``
    delivery dates on or after ``today``; nearest expiry first, then nearest strike first."""
    by_expiry: dict[dt.date, list[Any]] = {}
    for c in contracts:
        day = _delivery_date(c)
        if day is not None and day >= today and getattr(c, "code", None):
            by_expiry.setdefault(day, []).append(c)
    chosen: list[Any] = []
    for day in sorted(by_expiry)[:expiries]:
        strikes = sorted({float(getattr(c, "strike_price", 0) or 0) for c in by_expiry[day]} - {0.0})
        near = set(sorted(strikes, key=lambda k: (abs(k - atm), k))[: 2 * strikes_each_side + 1])
        picked = [c for c in by_expiry[day] if float(getattr(c, "strike_price", 0) or 0) in near]
        chosen += sorted(picked, key=lambda c: (abs(float(c.strike_price) - atm), float(c.strike_price), c.code))
    return chosen


def ingest_option_ticks(
    src: ShioajiSource,
    store: HistStore,
    *,
    roots: Sequence[str],
    underlying: str,
    until: dt.date,
    lookback_days: int,
    expiries: int,
    strikes_each_side: int,
    max_calls: int,
    budget: UsageBudget,
    closed: Callable[[], bool] | None = None,
    force: bool = False,
    stats: Counter[str] | None = None,
) -> Counter[str]:
    """Whole-day ticks of listed near-the-money options, newest day first.

    Shioaji drops an option from the contract list when it expires and then cannot be queried, so these days are
    collected first: they are the data that disappears. Each contract code is its own product key.
    """
    stats = Counter() if stats is None else stats
    atm = src.reference_price(underlying)
    if atm is None:
        log.warning("option_ticks_skipped_no_reference", underlying=underlying)
        stats["option_skipped"] += 1
        return stats
    chosen: list[Any] = []
    for root in roots:
        try:
            listed = src.option_contracts(root)
        except SourceError as exc:
            log.error("option_contracts_failed", root=root, error=str(exc))
            stats["failed_products"] += 1
            continue
        chosen += select_option_contracts(
            listed, atm=atm, today=until, expiries=expiries, strikes_each_side=strikes_each_side
        )
    recent = weekdays(until - dt.timedelta(days=max(0, lookback_days) * 2 + 3), until)[-max(1, lookback_days) :]
    stats["option_contracts"] += len(chosen)
    with store.writer_locks(SOURCE, [c.code for c in chosen], "ticks"):
        pending = {c.code: set(store.pending_days(SOURCE, c.code, "ticks", recent, force=force)) for c in chosen}
        for day in reversed(recent):
            for c in chosen:
                expiry = _delivery_date(c)
                if day not in pending[c.code] or (expiry is not None and day > expiry):
                    continue
                target = _TickTarget(c.code, c, c.code, c.code, day, "option_day")
                if _fetch_tick_day(
                    src, store, target, budget=budget, max_calls=max_calls, closed=closed, stats=stats
                ):
                    return stats
    return stats


def _kbar_fetcher(
    src: ShioajiSource, product: str, floor: int, store: HistStore
) -> Callable[[dt.date, dt.date], WindowResult] | None:
    try:
        contract, query_code, code = src.contract(product)
    except SourceError as exc:
        log.error("contract_lookup_failed", product=product, error=str(exc))
        return None

    def fetch(start: dt.date, end: dt.date) -> WindowResult:
        remaining = src.remaining_bytes()
        if remaining < floor:
            return WindowResult([], code, PENDING_QUOTA, remaining, "usage below floor before the call", True)
        try:
            rows = convert_kbars(src.kbars(contract, start, end), product, query_code, code, store.clock_ns())
        except QuotaError as exc:
            return WindowResult([], code, PENDING_QUOTA, remaining, str(exc), True)
        after = src.remaining_bytes()
        if not rows and after < floor:
            return WindowResult([], code, PENDING_QUOTA, after, "empty result with usage below floor", True)
        return WindowResult(rows, code, None, after)

    return fetch


@locked_ingestion(SOURCE, "kbars")
def ingest_kbars(
    src: ShioajiSource,
    store: HistStore,
    *,
    products: Sequence[str],
    since: dt.date,
    until: dt.date,
    min_remaining_bytes: int,
    force: bool,
) -> Counter[str]:
    """1-minute K bars per product in windows from the oldest pending weekday; quota trouble stops every product."""
    totals: Counter[str] = Counter()
    for product in products:
        fetch = _kbar_fetcher(src, product, min_remaining_bytes, store)
        if fetch is None:
            totals["failed_products"] += 1
            continue
        totals.update(
            run_kbar_windows(
                store,
                source=SOURCE,
                product=product,
                since=since,
                until=until,
                chunk_days=KBAR_CHUNK_DAYS,
                force=force,
                fetch=fetch,
            )
        )
        if totals["stopped"]:
            break
    return totals
