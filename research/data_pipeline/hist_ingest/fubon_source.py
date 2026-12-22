"""Fubon source: 1-minute K bars from rest_client.futopt.historical.candles.

A series is a futures product with a contract month (continuous "1!"/"2!"/"3!", a month yyyyMM or a weekly
yyyyMMWn) or an option (product, contract month, strike, CALL/PUT); see FubonSeries. The continuous front month
"1!" keeps the bare product as its key, so rows written before series support stay where they are.

Credentials come from the environment and mirror feed_adapter/fubon/session_runtime.py:
sdk.apikey_login(HFT_FUBON_PERSONAL_ID, HFT_FUBON_API_KEY, HFT_FUBON_CERT_PATH[, HFT_FUBON_CERT_PASSWORD]),
then sdk.init_realtime(). A relative cert path is resolved against the --env-file directory.
The SDK is imported lazily, so this module loads without fubon_neo.

Both sessions ("regular", "afterhours") are fetched per window of at most 180 calendar days. The response
shape (a ``data`` list of dicts with date/open/high/low/close/volume, an optional delivery-month ``symbol``) is
UNVERIFIED without a live login, so the converter is strict about the fields it needs. Without a delivery-month
code in the response, contract_code is "" and query_code "1!". Timestamp labels: see model.py.

From Fubon's documentation (market-data-future/http-api/historical/candles, read 2026-12-21): a range must be
shorter than one year; minute bars start 2017-06; a candle with no trade has null prices, and a query with no data
answers 404 instead of an empty list. A null-price candle is skipped and a 404 counts as an empty reply. The
historical endpoint allows 60 calls per minute per account; a 429 means wait one minute.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

import structlog

from .model import (
    KbarRow,
    SourceError,
    classify_session,
    futures_month_code,
    iso_to_utc_ns,
    option_month_code,
    scale_price,
)
from .ratelimit import RateLimiter
from .store import HistStore, WindowResult, locked_ingestion, run_kbar_windows

log = structlog.get_logger("hist_ingest.fubon")

SOURCE = "fubon"
QUERY_CODE = "1!"
CHUNK_DAYS = 180  # the API wants a range shorter than one year
SESSIONS = ("regular", "afterhours")
MAX_RETRIES = 3
RETRY_SLEEP_S = 61.0
CALL_TIMEOUT_S = 90.0


class BudgetExhaustedError(Exception):
    """The run's call or time budget is spent; the window in hand is left pending, not FAILED."""


class CallTimeoutError(BudgetExhaustedError):
    """A candles call did not return in time. The run stops with the window pending, so the next run starts
    with a fresh login instead of waiting on a connection that has stopped answering."""


class FubonSeries(NamedTuple):
    """One candle series. ``key`` is the stored ``product`` and watermark key, unique per series."""

    product: str
    contract_month: str = QUERY_CODE
    strike: int | None = None
    call_put: str | None = None

    @property
    def is_option(self) -> bool:
        return self.strike is not None

    @property
    def key(self) -> str:
        if self.is_option:
            return f"{self.product}{self.contract_month}{(self.call_put or '')[:1]}{self.strike}"
        return self.product if self.contract_month == QUERY_CODE else f"{self.product}{self.contract_month}"

    @property
    def contract_code(self) -> str:
        if self.is_option:
            return option_month_code(self.product, self.contract_month, int(self.strike or 0), self.call_put == "CALL")
        return futures_month_code(self.product, self.contract_month)

    def params(self) -> dict[str, Any]:
        params: dict[str, Any] = {"product": self.product, "contractMonth": self.contract_month}
        if self.is_option:
            params |= {"strikePrice": self.strike, "callPut": self.call_put}
        return params


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _logout(sdk: Any) -> None:
    try:
        sdk.logout()
    except Exception as exc:
        log.warning("fubon_logout_failed", error=type(exc).__name__)


class FubonSource:
    """A logged-in Fubon SDK and its futopt REST client; at most 50 calls per 60 s."""

    def __init__(
        self,
        sdk: Any,
        rest: Any,
        *,
        limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_calls: int | None = None,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        call_timeout_s: float = CALL_TIMEOUT_S,
    ) -> None:
        self.sdk, self.rest, self.limiter, self._sleep = sdk, rest, limiter or RateLimiter(50, 60.0), sleep
        self.max_calls, self.deadline, self._clock, self.calls = max_calls, deadline, clock, 0
        self.call_timeout_s = call_timeout_s

    @classmethod
    def connect(cls) -> FubonSource:
        person = os.getenv("HFT_FUBON_PERSONAL_ID") or os.getenv("HFT_FUBON_ACCOUNT", "")
        key, password, cert = (
            os.getenv(n, "") for n in ("HFT_FUBON_API_KEY", "HFT_FUBON_CERT_PASSWORD", "HFT_FUBON_CERT_PATH")
        )
        if not person or not key or not cert:
            raise SourceError("HFT_FUBON_PERSONAL_ID, HFT_FUBON_API_KEY and HFT_FUBON_CERT_PATH must be set")
        try:
            from fubon_neo.sdk import FubonSDK
        except ImportError as exc:
            raise SourceError("fubon_neo is not installed") from exc
        sdk = FubonSDK()
        try:
            accounts = _apikey_login(sdk, person, key, cert, password)
            if accounts and getattr(accounts, "data", None):
                sdk.init_realtime()
                return cls(sdk, sdk.marketdata.rest_client.futopt)
        except Exception as exc:
            _logout(sdk)
            raise SourceError(f"fubon login failed: {type(exc).__name__}") from exc
        _logout(sdk)
        raise SourceError("fubon login returned no accounts")

    def close(self) -> None:
        _logout(self.sdk)

    def _timed_call(self, params: dict[str, Any]) -> Any:
        """The SDK call on a daemon thread; raises CallTimeoutError after ``call_timeout_s``.

        The SDK takes no timeout, and on 2026-12-22 one call blocked on its socket for over 10 minutes. A thread
        that never returns is left behind; the run ends right after, so at most one is left per run.
        """
        outcome: list[tuple[bool, Any]] = []
        done = threading.Event()

        def call() -> None:
            try:
                outcome.append((True, self.rest.historical.candles(**params)))
            except Exception as exc:
                outcome.append((False, exc))
            finally:
                done.set()

        threading.Thread(target=call, name="fubon-candles", daemon=True).start()
        if not done.wait(self.call_timeout_s):
            raise CallTimeoutError(f"fubon candles did not answer within {self.call_timeout_s:.0f} s")
        ok, value = outcome[0]
        if ok:
            return value
        raise value

    def _spend(self) -> None:
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise BudgetExhaustedError(f"fubon call budget of {self.max_calls} spent")
        if self.deadline is not None and self._clock() >= self.deadline:
            raise BudgetExhaustedError("fubon run time budget spent")
        self.calls += 1

    def candles(
        self, series: FubonSeries | str, session: str, start: dt.date, end: dt.date, *, timeframe: str = "1"
    ) -> Any:
        """One candles call; 404 is an empty reply; on 429 sleep 61 s and retry up to 3 times, then SourceError."""
        series = FubonSeries(series) if isinstance(series, str) else series
        params = series.params() | {"timeframe": timeframe, "session": session}
        params |= {"from": start.isoformat(), "to": end.isoformat()}
        for attempt in range(MAX_RETRIES + 1):
            self._spend()
            self.limiter.acquire()
            try:
                resp = self._timed_call(params)
            except CallTimeoutError:
                raise
            except Exception as exc:
                code = getattr(exc, "status_code", None)
                if code == 404:
                    return {"data": []}
                if code != 429:
                    raise SourceError(f"fubon candles failed: {type(exc).__name__} status={code}") from exc
            else:
                status = _get(resp, "statusCode")
                if status is None or 200 <= int(status) < 300:
                    return resp
                if int(status) == 404:
                    return {"data": []}
                if int(status) != 429:
                    raise SourceError(f"fubon candles returned statusCode {status}")
            if attempt < MAX_RETRIES:
                log.warning("fubon_rate_limited", attempt=attempt + 1, sleep_s=RETRY_SLEEP_S)
                self._sleep(RETRY_SLEEP_S)
        raise SourceError(f"fubon rate limited (429) after {MAX_RETRIES} retries")


_CANDLE_FIELDS = ("date", "open", "high", "low", "close", "volume")


def _candle_prices(c: Any) -> tuple[Any, Any, Any, Any] | None:
    """(open, high, low, close), or None for a candle with no trade (null close).

    Every field must be present; only its value may be null. A null open is taken as the close, and a null high or
    low (the exchange gave none) as the larger or smaller of open and close.
    """
    if isinstance(c, dict) and any(k not in c for k in _CANDLE_FIELDS):
        raise SourceError("fubon candle lacks a required field")
    close = _get(c, "close")
    if close is None:
        return None
    open_ = _get(c, "open")
    open_ = close if open_ is None else open_
    high, low = _get(c, "high"), _get(c, "low")
    high = max(open_, close, key=float) if high is None else high
    low = min(open_, close, key=float) if low is None else low
    return open_, high, low, close


def convert_candles(
    resp: Any, *, product: str, ingest_ts: int, series: FubonSeries | None = None
) -> tuple[str, list[KbarRow]]:
    """(contract_code, rows). For "1!" contract_code is the response symbol or the candle's delivery month."""
    series = series or FubonSeries(product)
    symbol = str(_get(resp, "symbol") or "")
    fixed = series.contract_code
    code = fixed or (symbol if re.fullmatch(rf"{re.escape(series.product)}[A-L]\d", symbol) else "")
    try:
        rows = []
        data = _get(resp, "data")
        if not isinstance(data, list):
            raise SourceError("fubon candles reply has no usable data list")
        for c in data:
            prices = _candle_prices(c)
            if prices is None:
                continue
            ts = iso_to_utc_ns(_get(c, "date"))
            row_code = fixed or futures_month_code(series.product, str(_get(c, "contractMonth") or "")) or code
            rows.append(
                KbarRow(
                    SOURCE,
                    series.key,
                    series.contract_month,
                    row_code,
                    1,
                    classify_session(ts),
                    ts,
                    *(scale_price(p) for p in prices),
                    int(_get(c, "volume") or 0),
                    ingest_ts,
                )
            )
            code = code or row_code
    except (ArithmeticError, ValueError, TypeError) as exc:
        raise SourceError(f"unusable fubon candle: {type(exc).__name__}") from exc
    return code, rows


def _series_fetcher(src: FubonSource, store: HistStore, series: FubonSeries) -> Callable[..., WindowResult]:
    def fetch(start: dt.date, end: dt.date) -> WindowResult:
        rows: list[KbarRow] = []
        code = ""
        for session in SESSIONS:
            found, part = convert_candles(
                src.candles(series, session, start, end),
                product=series.product,
                ingest_ts=store.clock_ns(),
                series=series,
            )
            code, rows = code or found, rows + part
        return WindowResult(rows, code)

    return fetch


@locked_ingestion(SOURCE, "kbars")
def ingest_kbars(
    src: FubonSource, store: HistStore, *, products: Sequence[str], since: dt.date, until: dt.date, force: bool
) -> Counter[str]:
    """1-minute K bars per product in windows of at most 180 days from the oldest pending weekday."""
    totals: Counter[str] = Counter()
    for product in products:
        totals.update(
            run_kbar_windows(
                store,
                source=SOURCE,
                product=product,
                since=since,
                until=until,
                chunk_days=CHUNK_DAYS,
                force=force,
                fetch=_series_fetcher(src, store, FubonSeries(product)),
            )
        )
    return totals


def ingest_series(
    src: FubonSource,
    store: HistStore,
    jobs: Sequence[tuple[FubonSeries, dt.date, dt.date]],
    *,
    force: bool = False,
) -> Counter[str]:
    """(series, since, until) jobs in order; a spent call or time budget stops the run and leaves the rest pending."""
    totals: Counter[str] = Counter()
    for series, since, until in jobs:
        if since > until:
            continue
        try:
            totals.update(
                run_kbar_windows(
                    store,
                    source=SOURCE,
                    product=series.key,
                    since=since,
                    until=until,
                    chunk_days=CHUNK_DAYS,
                    force=force,
                    fetch=_series_fetcher(src, store, series),
                )
            )
        except BudgetExhaustedError as exc:
            log.info("fubon_budget_stop", reason=str(exc), calls=src.calls)
            totals["budget_stop"] += 1
            break
        totals["series"] += 1
    totals["calls"] = src.calls
    return totals


def _apikey_login(sdk: Any, person: str, key: str, cert: str, cert_pass: str) -> Any:
    """fubon_neo 2.5 apikey_login(personal_id, api_key, cert_path, cert_pass); without HFT_FUBON_CERT_PASSWORD the
    SDK default (personal_id) is used."""
    return sdk.apikey_login(person, key, cert, cert_pass) if cert_pass else sdk.apikey_login(person, key, cert)
