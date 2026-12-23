"""Which Fubon candle series to fetch: continuous futures months and TXO option series near the money.

Futures: each (product, contract month, first day) in ``futures`` becomes one series job ("1!" and "2!" by
default; Fubon serves "1!", "2!" and "3!", unadjusted, rolling the trading day after expiry).

Options: Fubon has no continuous option month and wants product, contract month, strike and CALL/PUT per call, so
each option series is its own job. For every expiry in [since, until] the plan:

1. derives the expiry date: monthly is the third Wednesday (``yyyyMM``); Wednesday weeklies are the other
   Wednesdays of the month (``yyyyMMWn``, n = which Wednesday); Friday weeklies are ``yyyyMMFn``. Holiday shifts
   are not modelled, which moves only the end of the fetch window (it is padded by ``END_PAD_DAYS``);
2. reads the underlying's 1-minute range over the series' life from hft.hist_kbars (Fubon TXF "1!"), so futures
   must be ingested first; an expiry with no underlying bars is skipped and planned again on a later run;
3. probes once (daily candles, regular session, one CALL near the middle of the range) whether the series exists.
   A 404 means it does not: the expiry is marked EMPTY and none of its strikes is fetched. The probe result is kept
   in hft.hist_ingest_watermark under ``<root><month>:probe`` on the expiry day. Weekly code formats (``Wn`` as
   the n-th Wednesday) are UNVERIFIED without a live login; a wrong guess shows up as every weekly probe EMPTY;
4. plans CALL and PUT at every ``strike_step`` from (range low - margin) to (range high + margin).

With ``option_source="listed"`` the strike guess above is replaced by the exchange's own list: every series in
hft.hist_opt_daily (see taifex_daily.py) with volume on some day in [since, until] becomes one job from its first
traded report day to its last plus ``LISTED_PAD_DAYS``, so Friday weeklies, 50-point strikes, far strikes and the
whole listed life are covered and nothing untraded is asked for. No probe is needed. A series whose watermark already
covers that span without a gap is left out of the job list, so a resumed run does not walk it again.

Cost per new option series is two calls (regular and afterhours) per window of up to 180 days; days already DONE or
EMPTY cost nothing. ``estimate_calls`` gives the number for a plan before anything is fetched.
"""

from __future__ import annotations

import datetime as dt
import math
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from typing import Any, NamedTuple

import structlog

from .fubon_source import SOURCE, BudgetExhaustedError, FubonSeries, FubonSource
from .model import DONE, EMPTY, PRICE_SCALE, TAIPEI, SourceError, settlement_day, weekdays
from .store import HistStore

log = structlog.get_logger("hist_ingest.fubon_plan")

DEFAULT_FUTURES = (
    ("TXF", "1!", dt.date(2017, 6, 1)),
    ("MXF", "1!", dt.date(2017, 6, 1)),
    ("TMF", "1!", dt.date(2024, 7, 29)),
    ("TXF", "2!", dt.date(2017, 6, 1)),
    ("MXF", "2!", dt.date(2017, 6, 1)),
    ("TMF", "2!", dt.date(2024, 7, 29)),
)
OPTION_KINDS = ("monthly", "weekly_wed", "weekly_fri")
LIFE_DAYS = {"monthly": 95, "weekly_wed": 21, "weekly_fri": 21}
END_PAD_DAYS = 3
SESSIONS_PER_WINDOW = 2
MAX_PROBE_FAILURES = 3
LISTED_PAD_DAYS = 3
OPTION_SOURCES = ("range", "listed")


class Expiry(NamedTuple):
    kind: str
    contract_month: str
    expiry: dt.date

    @property
    def life_start(self) -> dt.date:
        return self.expiry - dt.timedelta(days=LIFE_DAYS[self.kind])

    @property
    def life_end(self) -> dt.date:
        return self.expiry + dt.timedelta(days=END_PAD_DAYS)


def _month_days(year: int, month: int, weekday: int) -> list[dt.date]:
    first = dt.date(year, month, 1)
    day = first + dt.timedelta(days=(weekday - first.weekday()) % 7)
    days = []
    while day.month == month:
        days.append(day)
        day += dt.timedelta(days=7)
    return days


def option_expiries(since: dt.date, until: dt.date, kinds: Sequence[str]) -> list[Expiry]:
    """Expiries whose life overlaps [since, until], newest first."""
    unknown = set(kinds) - set(OPTION_KINDS)
    if unknown:
        raise ValueError(f"unknown option kinds: {sorted(unknown)}")
    found: list[Expiry] = []
    year, month = since.year, since.month
    last = (until + dt.timedelta(days=max(LIFE_DAYS.values()))).replace(day=1)
    while dt.date(year, month, 1) <= last:
        ym = f"{year}{month:02d}"
        third = settlement_day(year, month)
        if "monthly" in kinds:
            found.append(Expiry("monthly", ym, third))
        if "weekly_wed" in kinds:
            for n, day in enumerate(_month_days(year, month, 2), start=1):
                if day != third:
                    found.append(Expiry("weekly_wed", f"{ym}W{n}", day))
        if "weekly_fri" in kinds:
            for n, day in enumerate(_month_days(year, month, 4), start=1):
                found.append(Expiry("weekly_fri", f"{ym}F{n}", day))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    live = [e for e in found if e.life_end >= since and e.life_start <= until]
    return sorted(live, key=lambda e: (e.expiry, e.contract_month), reverse=True)


def strikes_for(low: int, high: int, *, step: int, margin: int) -> list[int]:
    """Strikes on a ``step`` grid covering [low - margin, high + margin] in index points."""
    if step <= 0 or high < low:
        return []
    first = math.floor((low - margin) / step) * step
    last = math.ceil((high + margin) / step) * step
    return list(range(max(first, step), last + 1, step))


def estimate_calls(n_series: int, n_windows: int = 1) -> int:
    return n_series * n_windows * SESSIONS_PER_WINDOW


_RANGE_SQL = (
    "SELECT min(low_scaled), max(high_scaled) FROM hft.hist_kbars FINAL "
    "WHERE source = {source:String} AND product = {product:String} AND timeframe_min = 1 "
    "AND bar_ts >= {start:Int64} AND bar_ts < {end:Int64}"
)


def _utc_ns(day: dt.date) -> int:
    return int(dt.datetime.combine(day, dt.time(0), tzinfo=TAIPEI).timestamp()) * 1_000_000_000


def underlying_range(store: HistStore, product: str, start: dt.date, end: dt.date) -> tuple[int, int] | None:
    """(low, high) in index points of the Fubon "1!" bars of ``product`` over [start, end], or None without bars."""
    params = {"source": SOURCE, "product": product, "start": _utc_ns(start), "end": _utc_ns(end + dt.timedelta(1))}
    rows = store.client.query(_RANGE_SQL, parameters=params).result_rows
    low, high = rows[0] if rows else (None, None)
    if not low or not high:
        return None
    return int(low) // PRICE_SCALE, -(-int(high) // PRICE_SCALE)


class OptionPlan(NamedTuple):
    expiry: Expiry
    strikes: list[int]
    since: dt.date
    until: dt.date

    def series(self, root: str) -> list[FubonSeries]:
        return [
            FubonSeries(root, self.expiry.contract_month, k, side) for k in self.strikes for side in ("CALL", "PUT")
        ]


def plan_options(
    store: HistStore,
    *,
    root: str,
    underlying: str,
    kinds: Sequence[str],
    since: dt.date,
    until: dt.date,
    step: int,
    margin: int,
) -> Iterator[OptionPlan]:
    for expiry in option_expiries(since, until, kinds):
        start, end = max(expiry.life_start, since), min(expiry.life_end, until)
        rng = underlying_range(store, underlying, start, end)
        if rng is None:
            log.info("option_expiry_skipped_no_underlying", contract_month=expiry.contract_month)
            continue
        yield OptionPlan(expiry, strikes_for(*rng, step=step, margin=margin), start, end)


def _probe_key(root: str, expiry: Expiry) -> str:
    return f"{root}{expiry.contract_month}:probe"


def series_exists(src: FubonSource, store: HistStore, root: str, plan: OptionPlan, *, force: bool) -> bool:
    """One daily-candle call near the money, remembered per expiry; True when Fubon has the series.

    "Absent" is kept only for an expiry that has passed by the run's last day. A series that has not expired
    yet can answer 404 because it is not listed or has not traded, so it is probed again on the next run.
    """
    key = _probe_key(root, plan.expiry)
    day = plan.expiry.expiry
    pending = plan.until < day
    status = None if force else store.day_statuses(SOURCE, key, "kbars", [day]).get(day)
    if status == DONE or (status == EMPTY and not pending):
        return status == DONE
    mid = plan.strikes[len(plan.strikes) // 2]
    probe = FubonSeries(root, plan.expiry.contract_month, mid, "CALL")
    data = src.candles(probe, "regular", plan.since, plan.until, timeframe="D")
    rows = data.get("data") if isinstance(data, dict) else getattr(data, "data", None)
    exists = bool(rows)
    if pending and not exists:
        return False
    store.mark_days(
        SOURCE, key, "kbars", [day], None, rows_by_day={day: 1} if exists else {}, note=f"probe strike {mid} CALL"
    )
    return exists


_LISTED_SQL = (
    "SELECT contract_month, strike_points, toString(call_put), min(report_day), max(report_day) "
    "FROM hft.hist_opt_daily FINAL WHERE source = 'taifex' AND root = {root:String} AND volume > 0 "
    "AND report_day >= {start:Date} AND report_day <= {end:Date} GROUP BY contract_month, strike_points, call_put"
)
_COVERED_SQL = (
    "SELECT product, min(trading_day), max(trading_day), countIf(status IN ('DONE', 'EMPTY')), count() "
    "FROM hft.hist_ingest_watermark FINAL WHERE source = {source:String} AND kind = 'kbars' "
    "AND startsWith(product, {root:String}) GROUP BY product"
)

Job = tuple[FubonSeries, dt.date, dt.date]


def _covered(store: HistStore, root: str) -> dict[str, tuple[dt.date, dt.date]]:
    """Series key -> (first, last) day of a gapless DONE/EMPTY watermark run."""
    rows = store.client.query(_COVERED_SQL, parameters={"source": SOURCE, "root": root}).result_rows
    return {
        str(key): (lo, hi)
        for key, lo, hi, skipped, total in rows
        if skipped == total and total >= len(weekdays(lo, hi))
    }


def listed_jobs(
    store: HistStore, *, root: str, since: dt.date, until: dt.date, months: Sequence[str] = ()
) -> list[Job]:
    """One job per series the exchange shows traded in [since, until]; newest last-trade first."""
    params = {"root": root, "start": since, "end": until}
    rows = store.client.query(_LISTED_SQL, parameters=params).result_rows
    covered = _covered(store, root)
    wanted = set(months)
    jobs: list[Job] = []
    for month, strike, cp, first, last in rows:
        if wanted and month not in wanted:
            continue
        series = FubonSeries(root, str(month), int(strike), "CALL" if cp == "C" else "PUT")
        start, end = max(first, since), min(last + dt.timedelta(days=LISTED_PAD_DAYS), until)
        days = weekdays(start, end) if start <= end else []
        if not days:
            continue
        span = covered.get(series.key)
        if span and span[0] <= days[0] and span[1] >= days[-1]:
            continue
        jobs.append((series, start, end))
    jobs.sort(key=lambda j: (j[2], j[0].contract_month, j[0].strike or 0, j[0].call_put or ""), reverse=True)
    return jobs


def listed_calls(jobs: Sequence[Job], chunk_days: int = 180) -> int:
    """Calls at most for ``jobs`` if none of their days is done yet: two sessions per window."""
    return sum(math.ceil(((end - start).days + 1) / chunk_days) for _, start, end in jobs) * SESSIONS_PER_WINDOW


def run_plan(
    src: FubonSource,
    store: HistStore,
    *,
    futures: Sequence[tuple[str, str, dt.date]],
    option_roots: Sequence[str],
    underlying: str,
    option_kinds: Sequence[str],
    option_since: dt.date,
    until: dt.date,
    strike_step: int,
    strike_margin: int,
    force: bool = False,
    ingest: Callable[..., Counter[str]] | None = None,
    option_source: str = "range",
    only_months: Sequence[str] = (),
) -> Counter[str]:
    """Futures series first (the option plan reads their range), then options newest expiry first."""
    if option_source not in OPTION_SOURCES:
        raise ValueError(f"unknown option source {option_source!r}")
    from .fubon_source import ingest_series

    ingest = ingest or ingest_series
    totals: Counter[str] = Counter()
    jobs = [(FubonSeries(product, month), first, until) for product, month, first in futures]
    totals.update(ingest(src, store, jobs, force=force))
    if not totals["budget_stop"] and option_source == "listed":
        for root in option_roots:
            listed = listed_jobs(store, root=root, since=option_since, until=until, months=only_months)
            totals["listed_jobs"] += len(listed)
            done = ingest(src, store, listed, force=force)
            totals.update({k: v for k, v in done.items() if k != "calls"})
            if done["budget_stop"]:
                break
    elif not totals["budget_stop"]:
        _run_options(
            src,
            store,
            totals,
            ingest,
            option_roots=option_roots,
            underlying=underlying,
            option_kinds=option_kinds,
            option_since=option_since,
            until=until,
            strike_step=strike_step,
            strike_margin=strike_margin,
            force=force,
        )
    totals["calls"] = src.calls
    return totals


def _run_options(
    src: FubonSource,
    store: HistStore,
    totals: Counter[str],
    ingest: Callable[..., Counter[str]],
    *,
    option_roots: Sequence[str],
    underlying: str,
    option_kinds: Sequence[str],
    option_since: dt.date,
    until: dt.date,
    strike_step: int,
    strike_margin: int,
    force: bool,
) -> None:
    for root in option_roots:
        for plan in plan_options(
            store,
            root=root,
            underlying=underlying,
            kinds=option_kinds,
            since=option_since,
            until=until,
            step=strike_step,
            margin=strike_margin,
        ):
            if not plan.strikes or not weekdays(plan.since, plan.until):
                continue
            try:
                if not series_exists(src, store, root, plan, force=force):
                    totals["expiries_absent"] += 1
                    continue
            except BudgetExhaustedError:
                totals["budget_stop"] += 1
                return
            except SourceError as exc:
                log.error("option_probe_failed", contract_month=plan.expiry.contract_month, error=str(exc))
                totals["failed"] += 1
                if totals["failed"] >= MAX_PROBE_FAILURES:
                    return
                continue
            totals["expiries"] += 1
            done = ingest(src, store, [(s, plan.since, plan.until) for s in plan.series(root)], force=force)
            totals.update({k: v for k, v in done.items() if k != "calls"})
            if done["budget_stop"]:
                return


def describe_plan(
    store: HistStore, *, option_roots: Sequence[str], underlying: str, kinds: Sequence[str], **kwargs: Any
) -> list[tuple[str, str, int, int]]:
    """(root, contract month, strikes, calls if nothing is done yet) per planned expiry, without broker calls."""
    rows = []
    for root in option_roots:
        for plan in plan_options(store, root=root, underlying=underlying, kinds=kinds, **kwargs):
            rows.append((root, plan.expiry.contract_month, len(plan.strikes), estimate_calls(2 * len(plan.strikes))))
    return rows
