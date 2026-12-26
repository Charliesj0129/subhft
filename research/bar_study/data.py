"""Bar store and the view of it that a strategy gets.

Times are Taipei wall-clock minutes (naive) and name the START of a bar. A session day runs from 15:00 of the evening
before to 13:45, so a night bar belongs to the day session that follows it. Prices are index points.
"""

from __future__ import annotations

import io
import subprocess
from collections.abc import Callable
from functools import cached_property
from pathlib import Path

import numpy as np
import pandas as pd

from hft_platform.alpha.evidence import data_root

PRODUCTS = ("TXF", "MXF", "TMF")
CLICKHOUSE_PRICE_SCALE = 1_000_000
_LOCAL_T = "toDateTime(intDiv(bar_ts, 1000000000) + 28800, 'UTC')"
_PRICES = ", ".join(f"{c}_scaled / {CLICKHOUSE_PRICE_SCALE} AS {c}" for c in ("open", "high", "low", "close"))
SETTLE_MIN_QUOTE = 10.0
SETTLE_MAX_DISAGREEMENT = 10.0


def store_root() -> Path:
    return data_root() / "bar_study"


def implied_settlement(quotes: pd.DataFrame) -> float:
    """Final settlement price from the closing quotes of a series on its last day.

    ``quotes`` has strike, cp, bid, ask. The exchange settles on the average of the index over the last half hour,
    which is nearly complete when the closing quotes stand, so strike + call (or strike - put) of a series that is in
    the money is that average. Using the future instead books its basis as profit. NaN when the quotes disagree.
    """
    q = quotes[(quotes.bid > 0) & (quotes.ask > quotes.bid)]
    mid = (q.bid + q.ask) / 2
    q = q.assign(width=q.ask - q.bid, settle=q.strike + np.where(q.cp == "C", mid, -mid))[mid > SETTLE_MIN_QUOTE]
    best = q.sort_values(["width", "strike", "cp"], kind="stable").head(6).settle
    if len(best) < 2 or best.max() - best.min() > SETTLE_MAX_DISAGREEMENT:
        return float("nan")
    return float(best.median())


def session_days(t: pd.Series, days: np.ndarray) -> np.ndarray:
    """Session day of each bar start; NaT after the last known day."""
    evening = (t.dt.hour >= 14).to_numpy()
    date = t.dt.normalize().to_numpy() + evening * np.timedelta64(1, "D")
    ix = np.searchsorted(days, date)
    return np.where(ix < len(days), days[np.minimum(ix, len(days) - 1)], np.datetime64("NaT"))


def container_query(sql: str) -> pd.DataFrame:
    """Read-only query through the client inside the local ClickHouse container, which needs no password here."""
    command = ["docker", "exec", "clickhouse", "clickhouse-client", "--readonly=1", "-q", f"{sql} FORMAT Parquet"]
    done = subprocess.run(command, capture_output=True, check=False)
    if done.returncode:
        raise FileNotFoundError(f"ClickHouse query failed: {done.stderr.decode(errors='replace').strip()[:500]}")
    return pd.read_parquet(io.BytesIO(done.stdout))


def _local_minutes(t: pd.Series) -> pd.Series:
    stamps = pd.to_datetime(t)
    return (stamps.dt.tz_localize(None) if stamps.dt.tz is not None else stamps).astype("datetime64[ns]")


def build(query: Callable[[str], pd.DataFrame] = container_query, root: Path | None = None) -> Path:
    """Export the bars from ClickHouse (read only) into parquet files under the data root.

    Options are read one year at a time: a series name starts with its year, so each query uses the index.
    """
    root = root or store_root()
    (root / "options").mkdir(parents=True, exist_ok=True)
    fut = {}
    for product in (*PRODUCTS, *(f"{p}2!" for p in PRODUCTS)):
        frame = query(
            f"SELECT {_LOCAL_T} AS t, toString(session) AS session, {_PRICES}, volume FROM hft.hist_kbars FINAL "
            f"WHERE source = 'fubon' AND timeframe_min = 1 AND product = '{product}' ORDER BY bar_ts"
        )
        frame["t"] = _local_minutes(frame.t)
        fut[product] = frame
    txf = fut["TXF"]
    days = np.sort(txf.t[txf.session == "day"].dt.normalize().unique())
    for product, frame in fut.items():
        frame["day"] = session_days(frame.t, days)
        frame.dropna(subset=["day"]).drop(columns="session").to_parquet(root / f"{product}.parquet", index=False)

    marks = query(
        "SELECT report_day AS day, toString(contract_month) AS series, strike_points AS strike, "
        f"toString(call_put) AS cp, close_scaled / {CLICKHOUSE_PRICE_SCALE} AS close, "
        f"best_bid_scaled / {CLICKHOUSE_PRICE_SCALE} AS bid, "
        f"best_ask_scaled / {CLICKHOUSE_PRICE_SCALE} AS ask "
        "FROM hft.hist_opt_daily FINAL WHERE session = 'day' ORDER BY day"
    )
    marks["day"] = pd.to_datetime(marks.day).astype("datetime64[ns]")
    marks["mark"] = np.where((marks.bid > 0) & (marks.ask > marks.bid), (marks.bid + marks.ask) / 2, marks.close)
    last = marks.groupby("series").day.transform("max")
    final = marks[(marks.day == last) & (last < marks.day.max())]
    rows = [(s, g.day.iloc[0], implied_settlement(g)) for s, g in final.groupby("series")]
    expiries = pd.DataFrame(rows, columns=["series", "expiry", "settle"]).sort_values("expiry")
    expiries.to_parquet(root / "expiries.parquet", index=False)
    marks.loc[marks.mark > 0, ["day", "series", "strike", "cp", "mark"]].to_parquet(root / "marks.parquet", index=False)

    for year in sorted({series[:4] for series in expiries.series}):
        frame = query(
            f"SELECT {_LOCAL_T} AS t, extract(product, '^TXO([0-9]+([WF][0-9])?)[CP]') AS series, "
            f"toInt32(extract(product, '[CP]([0-9]+)$')) AS strike, extract(product, '([CP])[0-9]+$') AS cp, "
            f"{_PRICES}, volume FROM hft.hist_kbars FINAL "
            f"WHERE source = 'fubon' AND timeframe_min = 1 AND product LIKE 'TXO{int(year)}%' ORDER BY bar_ts, product"
        )
        frame["t"] = _local_minutes(frame.t)
        for series, bars in frame.groupby("series"):
            if series in set(expiries.series):
                bars.drop(columns="series").to_parquet(root / "options" / f"{series}.parquet", index=False)
    return root


class Store:
    """The whole store, for the judge only. A strategy gets a :class:`Market`."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or store_root()
        if not (self.root / "expiries.parquet").is_file():
            raise FileNotFoundError(f"no bar store at {self.root}; run `python -m research bars build` first")
        self._options: dict[str, pd.DataFrame] = {}
        self._futures: dict[str, pd.DataFrame] = {}

    def futures(self, product: str) -> pd.DataFrame:
        if product not in self._futures:
            self._futures[product] = pd.read_parquet(self.root / f"{product}.parquet")
        return self._futures[product]

    def options(self, series: str) -> pd.DataFrame:
        if series not in self._options:
            path = self.root / "options" / f"{series}.parquet"
            columns = ["t", "strike", "cp", "open", "high", "low", "close", "volume"]
            self._options[series] = pd.read_parquet(path) if path.is_file() else pd.DataFrame(columns=columns)
        return self._options[series]

    @cached_property
    def expiries(self) -> pd.DataFrame:
        frame = pd.read_parquet(self.root / "expiries.parquet")
        return frame.dropna(subset=["settle"]).reset_index(drop=True)

    @cached_property
    def _marks(self) -> dict[str, pd.DataFrame]:
        return dict(iter(pd.read_parquet(self.root / "marks.parquet").groupby("series")))

    def marks(self, series: str, strike: int, cp: str) -> pd.Series:
        """Closing value of one option by session day: the middle of the closing quotes, else the last trade."""
        frame = self._marks.get(series)
        if frame is None:
            return pd.Series(dtype=float)
        return frame[(frame.strike == strike) & (frame.cp == cp)].set_index("day").mark

    @cached_property
    def days(self) -> np.ndarray:
        return np.sort(self.futures("TXF").day.unique())


class Market:
    """What had been recorded before ``now``. Every call returns a fresh copy."""

    def __init__(self, store: Store, now: pd.Timestamp) -> None:
        self._store, self.now = store, pd.Timestamp(now)

    def futures(self, product: str = "TXF") -> pd.DataFrame:
        """Front-month 1-minute bars: t, open, high, low, close, volume, day (session day)."""
        frame = self._store.futures(product)
        return frame[frame.t < self.now].reset_index(drop=True)

    def options(self, series: str) -> pd.DataFrame:
        """1-minute TXO bars of one expiry: t, strike, cp ('C' or 'P'), open, high, low, close, volume."""
        frame = self._store.options(series)
        return frame[frame.t < self.now].reset_index(drop=True)

    def expiries(self) -> pd.DataFrame:
        """Series and expiry day up to 45 days ahead (the listing calendar); a series may have no bars yet."""
        frame = self._store.expiries
        return frame.loc[frame.expiry <= self.now + pd.Timedelta(days=45), ["series", "expiry"]].reset_index(drop=True)
