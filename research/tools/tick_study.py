"""Judge a TXF strategy on seconds: quotes and trades of the day session, with the premise and gate of the bar study.

python -m research.tools.tick_study study FILE [--store FOLDER]
python -m research.tools.tick_study status

A strategy file explains itself in its docstring, with one line ``PREMISE:`` (who is wrong, and what should be seen
before cost) and one line ``VARIANTS:`` (how many versions were looked at). It defines ``position(x, past)``:

    x     one row per second of one day: t, bid, ask, bv1, av1, bv5, av5 (contracts at the best and the best five
          prices), nq (quote updates), last, buy, sell, vol, big (largest trade), nt (trades), symbol. No quote, no row.
          The trade columns are empty on days before 2026-03-16 and in seconds without a trade
    past  one row per earlier day: day, open, high, low, close of the middle price, spread (mean)

and returns a position between -1 and 1 for every row, decided with that row and the rows before it. It is filled one
second later at the quoted price; the day ends flat. Every study is a trial, whatever the result.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pandas as pd
import yaml

from hft_platform.alpha.evidence import data_root
from hft_platform.alpha.paths import repo_path
from research.bar_study import judge
from research.bar_study.engine import Result, StrategyError

RULES = Path("config/research/tick_study/rules.yaml")
Position = Callable[[pd.DataFrame, pd.DataFrame], Any]


class Ledger(judge.Ledger):
    """The same chained record as the bar study, in a folder of its own."""

    def __init__(self, root: Path | None = None) -> None:
        super().__init__(root)
        self.root = self.root.parent / "tick_study"
        self.path = self.root / "ledger.jsonl"


def load_rules() -> dict[str, Any]:
    rules: dict[str, Any] = yaml.safe_load(repo_path(RULES).read_text(encoding="utf-8"))
    return rules


def load_days(folder: Path, span: Sequence[Any]) -> dict[pd.Timestamp, pd.DataFrame]:
    """Day files TXF_YYYYMMDD.parquet between two dates, both included."""
    first, last = (pd.Timestamp(d) for d in span)
    files = {pd.Timestamp(f.stem[4:]): f for f in sorted(folder.glob("TXF_*.parquet"))}
    return {d: clean(pd.read_parquet(f)) for d, f in files.items() if first <= d <= last}


def clean(x: pd.DataFrame) -> pd.DataFrame:
    return x[(x.bid > 0) & (x.ask > x.bid)].reset_index(drop=True)


def summary(day: pd.Timestamp, x: pd.DataFrame) -> dict[str, Any]:
    mid = (x.bid + x.ask) / 2
    spread = float((x.ask - x.bid).mean())
    return {
        "day": day,
        "open": mid.iloc[0],
        "high": mid.max(),
        "low": mid.min(),
        "close": mid.iloc[-1],
        "spread": spread,
    }


def load_strategy(path: Path) -> Position:
    """The ``position`` function of a file that states its premise and its number of variants."""
    module = ModuleType("tick_strategy")
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    said = module.__doc__ or ""
    if not re.search(r"^PREMISE: .{40,}", said, re.M) or not re.search(r"^VARIANTS: \d+", said, re.M):
        raise StrategyError(f"{path}: the docstring needs a line PREMISE: and a line VARIANTS: with a number")
    found = getattr(module, "position", None)
    if not callable(found):
        raise StrategyError(f"{path} must define position(x, past)")
    return found


def ask(position: Position, x: pd.DataFrame, past: pd.DataFrame) -> np.ndarray:
    out = np.asarray(position(x.copy(), past.copy()), dtype=float)
    if out.shape != (len(x),) or not np.isfinite(out).all() or (np.abs(out) > 1).any():
        raise StrategyError("position(x, past) must return one finite number between -1 and 1 for every row")
    return out


def trade(x: pd.DataFrame, wanted: np.ndarray, costs: dict[str, float], delay: int) -> tuple[float, float]:
    """Gross from middle to middle and cost of one day, in points, for a position filled ``delay`` rows later."""
    held = np.r_[np.zeros(delay), wanted[: len(wanted) - delay]]
    held[-1] = 0.0
    mid = ((x.bid + x.ask) / 2).to_numpy(dtype=float)
    half = ((x.ask - x.bid) / 2).to_numpy(dtype=float)
    side = half + costs["commission_pts"] + costs["tax_rate"] * mid
    return float((held[:-1] * np.diff(mid)).sum()), float((np.abs(np.diff(held, prepend=0.0)) * side).sum())


def check_lookahead(position: Position, days: list[tuple[pd.DataFrame, pd.DataFrame]], cuts: int, seed: int) -> None:
    """With the rest of the day removed, the position up to that second must be the same."""
    rng = np.random.default_rng(seed)
    for i in rng.choice(len(days), min(cuts, len(days)), replace=False):
        x, past = days[i]
        cut = int(rng.integers(len(x) // 10, len(x)))
        if not np.array_equal(ask(position, x.iloc[:cut], past), ask(position, x, past)[:cut]):
            raise StrategyError(f"look-ahead: without the rows after {x.t.iloc[cut - 1]} the position before changes")


def study(path: Path, folder: Path, ledger: judge.Ledger) -> dict[str, Any]:
    """Judge a strategy on discovery days and record it as a trial, whatever the result."""
    rules = load_rules()
    days = load_days(folder, rules["days"]["discovery"])
    if len(days) < 2:
        raise FileNotFoundError(f"no discovery days in {folder}")
    position = load_strategy(path)
    table = pd.DataFrame([summary(d, x) for d, x in days.items()])
    known = [(x, table.iloc[:i]) for i, x in enumerate(days.values())]
    name = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
    check_lookahead(position, known, rules["lookahead_cuts"], int(name[:8], 16))
    done = [trade(x, ask(position, x, past), rules["costs"], rules["delay_seconds"]) for x, past in known]
    index = pd.DatetimeIndex(table.day, name="day")
    daily = pd.DataFrame(done, columns=["gross", "cost"], index=index).div(table.open.to_numpy(), axis=0)
    measured = judge.measure(Result(daily, 0, 0, 0), (index[0], index[-1]))
    market = pd.Series((table.close / table.open - 1).to_numpy(), index)
    said = judge.premise(daily, market, rules["premise"])
    row: dict[str, Any] = {"event": "study", "study": name, "measured": measured, "premise": said}
    row["failed"] = judge.failed_gates(measured, rules["discovery_gate"])
    gross, cost = np.mean(done, axis=0)
    row["points_per_day"] = {"gross": float(gross), "cost": float(cost)}
    if name not in {r["study"] for r in ledger.rows()}:
        ledger.save_study(name, path.read_text(encoding="utf-8"), daily.gross - daily.cost)
        ledger.append(**row)
    return row


def show(row: dict[str, Any]) -> str:
    m, said, pts = row["measured"], row["premise"], row["points_per_day"]
    verdict = "FAIL  " + "; ".join(row["failed"]) if row["failed"] else "PASS  sealed days wait for the owner"
    lines = [f"study {row['study']}, TXF by the second", f"  PREMISE: {said['answer'].upper()}"]
    if "effect" in said:
        lines += [
            f"    effect before cost {said['effect']:.2f} ({said['low']:.2f} to {said['high']:.2f})",
            f"    needed {said['needed']:.2f}",
            f"    {said['days_to_tell']:.0f} days would show it, {said['days']:.0f} were used",
        ]
    lines += [
        f"  points a day: {pts['gross']:.2f} before cost, cost {pts['cost']:.2f}",
        f"  Sharpe {m['sharpe']:.2f}   cost x1.5 {m['sharpe_cost_x1_5']:.2f}   p {m['p_value']:.4f}",
        f"  halves {m['sharpe_first_half']:.2f} / {m['sharpe_second_half']:.2f}   active days {m['active_days']:.0f}",
        f"  without the best 5 days {m['sharpe_without_best_5_days']:.2f}",
        f"  DISCOVERY GATE: {verdict}",
    ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=("study", "status"))
    p.add_argument("file", type=Path, nargs="?")
    p.add_argument("--store", type=Path)
    a = p.parse_args(argv)
    ledger = Ledger()
    if a.what == "status" or a.file is None:
        rows = ledger.rows()
        sys.stdout.write(f"tried {len(rows)}, passed the discovery gate {sum(not r['failed'] for r in rows)}\n")
        return 0
    try:
        sys.stdout.write(show(study(a.file, a.store or data_root() / "ticks", ledger)))
    except (judge.Refused, StrategyError, FileNotFoundError) as exc:
        sys.stdout.write(f"REFUSED: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
