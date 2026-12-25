"""Turns a strategy's trades into daily returns. Fills, costs, rolls and settlement are decided here.

A strategy file defines ``trades(m)`` and returns a table with one row per trade:

    t           Taipei minute at which the order is sent; only bars that START BEFORE t may have been used
    instrument  "TXF", "MXF", "TMF" (front month) or "TXO:<series>:<C|P>:<strike>", e.g. "TXO:202612W4:C:37500"
    qty         signed contracts; a position is closed by the opposite trade, or by settlement for an option

An order fills at the open of the first bar at or after ``t``, so a price nobody traded at cannot be used.
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

import numpy as np
import pandas as pd

from research.backtest.cost_models import load_cost_profile

from .data import PRODUCTS, Market, Store

OPTION_POINT_VALUE = 50
LATE_FILL = np.timedelta64(10, "m")
LONGER_THAN_ANY_HOLIDAY = np.timedelta64(12, "D")
COLUMNS = ["t", "instrument", "qty"]


class StrategyError(ValueError):
    """The strategy's file or its trades cannot be judged."""


class Result(NamedTuple):
    """``daily`` has gross and cost per session day, as a fraction of the value of one TXF contract the day before."""

    daily: pd.DataFrame
    orders: int
    unfilled: int
    late: int


def run_strategy(path: Path, market: Market) -> pd.DataFrame:
    """Execute the file in a new module and return its trades, checked, netted and sorted."""
    module = ModuleType("bar_strategy")
    module.__file__ = str(path)
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    if not callable(getattr(module, "trades", None)):
        raise StrategyError(f"{path} must define trades(m)")
    out = module.trades(market)
    if not isinstance(out, pd.DataFrame) or not set(COLUMNS) <= set(out.columns):
        raise StrategyError(f"trades(m) must return a DataFrame with columns {COLUMNS}")
    out = out[COLUMNS].copy()
    out["t"] = pd.to_datetime(out.t).astype("datetime64[ns]")
    out["qty"] = out.qty.astype(float)
    if out.t.isna().any() or not np.isfinite(out.qty).all():
        raise StrategyError("a trade has no time or no finite quantity")
    out = out.groupby(["t", "instrument"], as_index=False, sort=True).qty.sum()
    return out[(out.qty != 0) & (out.t <= market.now)].reset_index(drop=True)


def _fills(bars: pd.DataFrame, t: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    stamps = bars.t.to_numpy()
    ix = np.searchsorted(stamps, t)
    ok = ix < len(stamps)
    ok[ok] = stamps[ix[ok]] - t[ok] <= LONGER_THAN_ANY_HOLIDAY
    return ix, ok


def option_tick(price: np.ndarray) -> np.ndarray:
    return np.select([price < 10, price < 50, price < 500, price < 1000], [0.1, 0.5, 1.0, 5.0], 10.0)


def _future(store: Store, product: str, trades: pd.DataFrame, days: np.ndarray, costs: dict[str, Any]) -> list[Any]:
    """Daily gross and cost of the front-month series.

    On a settlement day the series switches to the next month, so the next day is measured from that month's price at
    the last minute both traded. Measuring it from the old month would book the calendar spread as profit.
    """
    bars = store.futures(product)
    bars = bars[bars.day.isin(days)]
    profile = load_cost_profile(product)
    close = bars.groupby("day").close.last().reindex(days).ffill().to_numpy()
    settled = np.isin(days, store.expiries.expiry[store.expiries.series.str.len() == 6].to_numpy())
    second = store.futures(f"{product}2!")
    second = second[second.day.isin(days[settled]) & (second.t.dt.hour * 60 + second.t.dt.minute < 13 * 60 + 30)]
    reference = close.copy()
    after_roll = second.groupby("day").close.last().reindex(days).to_numpy()
    reference[settled] = after_roll[settled]

    ix, ok = _fills(bars, trades.t.to_numpy())
    qty, ix = trades.qty.to_numpy()[ok], ix[ok]
    price = bars.open.to_numpy()[ix]
    day = np.searchsorted(days, bars.day.to_numpy()[ix])
    late = int((bars.t.to_numpy()[ix] - trades.t.to_numpy()[ok] > LATE_FILL).sum())

    def per_side(p: np.ndarray) -> np.ndarray:
        slip = np.maximum(costs["futures_slippage_min_pts"], costs["futures_slippage_rate"] * p)
        return profile.commission_pts_per_side + costs["futures_tax_rate"] * p + slip

    n = len(days)
    traded = np.bincount(day, qty, n)
    held = np.cumsum(traded)
    before = np.r_[0.0, held[:-1]]
    carry = np.r_[0.0, close[1:] - reference[:-1]]
    if np.isnan(carry[before != 0]).any():
        raise StrategyError(f"{product}: a position is held over a roll that has no second-month price")
    close = np.nan_to_num(close)
    gross = np.where(before != 0, before * carry, 0.0) + traded * close - np.bincount(day, qty * price, n)
    cost = np.bincount(day, np.abs(qty) * per_side(price), n) + 2 * np.abs(held) * settled * per_side(close)
    return [gross * profile.point_value_nwd, cost * profile.point_value_nwd, int((~ok).sum()), late]


def _option(store: Store, name: str, trades: pd.DataFrame, days: np.ndarray, costs: dict[str, Any]) -> list[Any]:
    """Daily gross and cost of one option; a series that settles after the last day is left out, not half judged."""
    try:
        _, series, cp, strike_text = name.split(":")
        strike = int(strike_text)
    except ValueError as exc:
        raise StrategyError(f"unknown instrument {name!r}") from exc
    known = store.expiries[store.expiries.series == series]
    if cp not in ("C", "P") or known.empty:
        raise StrategyError(f"unknown option {name!r}")
    expiry, settle = known.expiry.iloc[0], float(known.settle.iloc[0])
    bars = store.options(series)
    bars = bars[(bars.strike == strike) & (bars.cp == cp)]
    ix, ok = _fills(bars, trades.t.to_numpy())
    qty, ix = trades.qty.to_numpy()[ok], ix[ok]
    n = len(days)
    gross, cost = np.zeros(n), np.zeros(n)
    late = int((bars.t.to_numpy()[ix] - trades.t.to_numpy()[ok] > LATE_FILL).sum())
    if not len(qty):
        return [gross, cost, int((~ok).sum()), late]
    price, stamp = bars.open.to_numpy(dtype=float)[ix], bars.t.iloc[ix]
    date = stamp.dt.normalize().to_numpy() + (stamp.dt.hour >= 14).to_numpy() * np.timedelta64(1, "D")
    day = np.searchsorted(days, date)
    if day.max() >= n or expiry > days[-1]:
        return [gross, cost, len(trades), 0]
    end = int(np.searchsorted(days, expiry.to_datetime64()))
    payoff = max(settle - strike, 0.0) if cp == "C" else max(strike - settle, 0.0)
    first = int(day.min())
    marks = store.marks.get((series, strike, cp), pd.Series(dtype=float)).reindex(days[first : end + 1]).to_numpy(float)
    value = float(price[0])
    held = 0.0
    slip = np.maximum(option_tick(price), costs["option_slippage_rate"] * price)
    side = np.abs(qty) * (costs["option_commission_pts"] + costs["option_tax_rate"] * price + slip)
    for i in range(first, end + 1):
        now = day == i
        mark = payoff if i == end else marks[i - first]
        if not np.isfinite(mark):
            mark = float(price[now][-1]) if now.any() else value
        gross[i] = held * (mark - value) + float((qty[now] * (mark - price[now])).sum())
        cost[i] = float(side[now].sum())
        held += float(qty[now].sum())
        value = mark
    if payoff > 0:
        cost[end] += abs(held) * (costs["option_commission_pts"] + costs["futures_tax_rate"] * settle)
    return [gross * OPTION_POINT_VALUE, cost * OPTION_POINT_VALUE, int((~ok).sum()), late]


def evaluate(store: Store, trades: pd.DataFrame, last_day: pd.Timestamp, costs: dict[str, Any]) -> Result:
    """Daily results from the first day of the store to ``last_day``; the caller cuts out its window."""
    days = store.days[store.days <= last_day.to_datetime64()]
    gross, cost = np.zeros(len(days)), np.zeros(len(days))
    unfilled = late = 0
    for name, group in trades.groupby("instrument"):
        price = _future if name in PRODUCTS else _option
        g, c, missed, waited = price(store, str(name), group, days, costs)
        gross, cost, unfilled, late = gross + g, cost + c, unfilled + missed, late + waited
    txf = store.futures("TXF")
    level = txf[txf.day.isin(days)].groupby("day").close.last().reindex(days).to_numpy() * 200
    base = np.r_[level[0], level[:-1]]
    daily = pd.DataFrame({"gross": gross / base, "cost": cost / base}, index=pd.DatetimeIndex(days, name="day"))
    return Result(daily, len(trades), unfilled, late)
