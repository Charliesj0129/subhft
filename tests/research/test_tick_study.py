"""The second-by-second judge on made-up days whose answers can be worked out by hand."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from research.bar_study.engine import StrategyError
from research.tools import tick_study as ts

COSTS = {"commission_pts": 0.5, "tax_rate": 0.0}
SAYS = '"""A rule.\n\nPREMISE: {premise}\nVARIANTS: 1\n"""\nimport numpy as np\n'
HEAD = SAYS.format(premise="people who hurry push the price, and it comes back within ten seconds")


def _day(mid: list[float] | np.ndarray, start: str = "2026-06-01 08:45") -> pd.DataFrame:
    mid = np.asarray(mid, dtype=float)
    return pd.DataFrame({"t": pd.date_range(start, periods=len(mid), freq="s"), "bid": mid - 1, "ask": mid + 1})


def test_an_order_fills_one_second_later_and_pays_half_the_spread_on_each_side() -> None:
    x = _day([100, 101, 103, 106, 110])
    gross, cost = ts.trade(x, np.array([1.0, 1.0, 0.0, 0.0, 0.0]), COSTS, 1)
    assert gross == pytest.approx(106 - 101)
    assert cost == pytest.approx(2 * (1.0 + 0.5))


def test_the_day_ends_flat() -> None:
    x = _day([100, 101, 103])
    gross, cost = ts.trade(x, np.ones(3), COSTS, 1)
    assert (gross, cost) == (pytest.approx(103 - 101), pytest.approx(3.0))


@pytest.fixture
def lab(tmp_path: Path) -> tuple[Path, ts.Ledger, Path]:
    """Forty days on which the price swings, so that every move of the last second goes on for one more."""
    store = tmp_path / "ticks"
    store.mkdir()
    rng = np.random.default_rng(5)
    for day in pd.bdate_range("2026-06-01", periods=40):
        steps = np.repeat(rng.choice([-3.0, 3.0], 100), 6) + rng.normal(0, 0.1, 600)
        _day(20_000 + np.cumsum(steps), f"{day:%Y-%m-%d} 08:45").to_parquet(store / f"TXF_{day:%Y%m%d}.parquet")
    _day([1.0, 2.0], "2026-09-01 08:45").to_parquet(store / "TXF_20260901.parquet")
    return store, ts.Ledger(tmp_path / "evidence"), tmp_path


def _write(folder: Path, body: str, head: str = HEAD) -> Path:
    path = folder / "s.py"
    path.write_text(head + body)
    return path


FOLLOW = "def position(x, past):\n    return np.sign((x.bid - x.bid.shift({n})).fillna(0)).to_numpy()\n"


def test_a_real_effect_is_supported_passes_and_is_recorded_once(lab: tuple[Path, ts.Ledger, Path]) -> None:
    store, ledger, folder = lab
    path = _write(folder, FOLLOW.format(n=1))
    row = ts.study(path, store, ledger)
    assert row["premise"]["answer"] == "supported" and row["failed"] == []
    assert row["premise"]["days"] == 40  # the sealed day in the folder is not read
    ts.study(path, store, ledger)
    assert len(ledger.rows()) == 1
    assert "DISCOVERY GATE: PASS" in ts.show(row)


def test_a_rule_that_sees_the_next_second_is_refused(lab: tuple[Path, ts.Ledger, Path]) -> None:
    store, ledger, folder = lab
    with pytest.raises(StrategyError, match="look-ahead"):
        ts.study(_write(folder, FOLLOW.format(n=-1)), store, ledger)
    assert ledger.rows() == []


@pytest.mark.parametrize(
    ("head", "body", "reason"),
    [
        (SAYS.format(premise="too short"), FOLLOW.format(n=1), "PREMISE"),
        (HEAD, "def position(x, past):\n    return np.full(len(x), 2.0)\n", "between -1 and 1"),
        (HEAD, "def position(x, past):\n    return np.zeros(3)\n", "for every row"),
        (HEAD, "def other(x, past):\n    return 0\n", "must define position"),
    ],
)
def test_a_file_that_cannot_be_judged_is_refused(
    lab: tuple[Path, ts.Ledger, Path], head: str, body: str, reason: str
) -> None:
    store, ledger, folder = lab
    with pytest.raises(StrategyError, match=reason):
        ts.study(_write(folder, body, head), store, ledger)


def test_the_past_holds_earlier_days_only(lab: tuple[Path, ts.Ledger, Path]) -> None:
    store, ledger, folder = lab
    body = "def position(x, past):\n    assert past.day.max() < x.t.iloc[0].normalize() if len(past) else True\n"
    row = ts.study(_write(folder, body + "    return np.zeros(len(x))\n"), store, ledger)
    assert row["premise"]["answer"] == "cannot_tell"
    assert any(f.startswith("active_days") for f in row["failed"])
