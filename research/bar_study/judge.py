"""Premise, gates, look-ahead check, ledger and the completion rule.

Three properties do the work:

* A study answers two questions. :func:`premise` says what the days say about the idea itself, before cost: one of
  :data:`PREMISES`. The discovery gate says whether the strategy is worth a held-out read. Neither stands for the other.
* Held-out days are a budget, not a single shot. At most ``max_reads`` strategies are ever read there and each must
  reach p < p_max. A failed read answers FAIL and one of :data:`FAIL_REASONS`, never a number, so the next hypothesis
  cannot be fitted to it. A PASS admits to forward testing; only one that also meets ``strong_gate`` is called strong.
* Whether research is finished is computed from what was tried, not stated by whoever did the work.

An account that can edit this repository and read the store can bypass both. Results count only when the judge is
identical to origin/main (:func:`judge_changes`) and can be repeated from a clean checkout.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import yaml
from scipy.stats import norm

from hft_platform.alpha import evidence, stats
from hft_platform.alpha.paths import repo_path, repo_root

from .data import Market, Store
from .engine import Result, StrategyError, evaluate, run_strategy

RULES = Path("config/research/bar_study/rules.yaml")
PROGRAM = Path("config/research/bar_study/program.yaml")
JUDGE_PATHS = (
    "research/bar_study",
    str(RULES),
    "config/research/cost_profiles.yaml",
    "research/backtest/cost_models.py",
    "src/hft_platform/alpha/stats.py",
)
YEAR = 250
POWER = 0.8
PREMISES = {
    "supported": "the effect is there before cost, and may be large enough to pay",
    "too_small": "the effect is there, but it cannot pay its cost; look for a cheaper way to trade it, not for a better rule",
    "refuted": "there is no effect that could pay its cost; close this form of the idea",
    "cannot_tell": "these days cannot decide; that is not a failure of the idea",
}
FAIL_REASONS = {
    "too_weak": "on the held-out days it is within what luck gives; not proof it is worthless, only new data can decide",
    "cost": "it does not survive costs half as large again",
    "too_few_days": "it trades on too few held-out days to judge",
}


class Refused(RuntimeError):
    """The request breaks a rule; nothing was read or recorded."""


def load_rules() -> dict[str, Any]:
    rules: dict[str, Any] = yaml.safe_load(repo_path(RULES).read_text(encoding="utf-8"))
    return rules


def load_mechanisms() -> dict[str, dict[str, Any]]:
    program = yaml.safe_load(repo_path(PROGRAM).read_text(encoding="utf-8"))
    return {m["id"]: m for m in program["mechanisms"]}


def window(rules: dict[str, Any], name: str) -> tuple[pd.Timestamp, pd.Timestamp]:
    first, last = rules["windows"][name]
    return pd.Timestamp(first), pd.Timestamp(last)


def judge_changes() -> list[str]:
    """Judge files that differ from origin/main; not empty means that results do not count."""
    root = repo_root()
    diff = subprocess.run(
        ["git", "diff", "--name-only", "origin/main", "--", *JUDGE_PATHS], cwd=root, capture_output=True, text=True
    )
    new = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", *JUDGE_PATHS],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if diff.returncode or new.returncode:
        return ["origin/main cannot be read"]
    return sorted({*diff.stdout.split(), *new.stdout.split()})


def judge_digest() -> str:
    """Identity of the judge files as they are on disk now. A study counts only for the judge that measured it."""
    digest = hashlib.sha256()
    for entry in JUDGE_PATHS:
        path = repo_path(entry)
        for file in sorted(path.rglob("*")) if path.is_dir() else [path]:
            if file.is_file() and "__pycache__" not in file.parts:
                digest.update(f"{file.relative_to(repo_root())}\0".encode() + file.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


class Ledger:
    """Append-only record under the evidence root. Each line carries the hash of the one before it."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or evidence.evidence_root()) / "bar_study"
        self.path = self.root / "ledger.jsonl"

    def rows(self) -> list[dict[str, Any]]:
        return list(self._read())

    def _read(self) -> Iterator[dict[str, Any]]:
        previous = ""
        for number, line in enumerate(self.path.read_text().splitlines() if self.path.exists() else [], start=1):
            row = json.loads(line)
            if row["previous"] != previous:
                raise Refused(f"{self.path}:{number} does not follow the line before it: the ledger was edited")
            previous = hashlib.sha256(line.encode()).hexdigest()
            yield row

    def append(self, *, refuse: Callable[[list[dict[str, Any]]], str | None] = lambda _: None, **row: Any) -> None:
        """Extend the record; an edited one is refused, and so is a row for which ``refuse`` gives a reason.

        The lock covers the check and the write, so agents that work at the same time cannot break the chain or
        spend the same held-out read twice.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            reason = refuse(self.rows())
            if reason is not None:
                raise Refused(reason)
            lines = self.path.read_text(encoding="utf-8").splitlines()
            previous = hashlib.sha256(lines[-1].encode()).hexdigest() if lines else ""
            fh.write(json.dumps({**row, "previous": previous}, sort_keys=True) + "\n")

    def save_study(self, study: str, code: str, daily: pd.Series) -> None:
        folder = self.root / "studies" / study
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "strategy.py").write_text(code, encoding="utf-8")
        daily.to_frame("net").to_csv(folder / "daily.csv")

    def daily(self, study: str) -> pd.Series:
        frame = pd.read_csv(self.root / "studies" / study / "daily.csv", index_col="day", parse_dates=True)
        return frame.net


def sharpe(values: pd.Series) -> float:
    return stats.sharpe_ratio(values.to_numpy(), annualization=YEAR)


def measure(result: Result, span: tuple[pd.Timestamp, pd.Timestamp]) -> dict[str, float]:
    daily = result.daily.loc[span[0] : span[1]]
    net = daily.gross - daily.cost
    middle = len(net) // 2
    kept = net.copy()
    kept[net.nlargest(5).index] = 0.0
    skewness, kurtosis = stats.sample_skew_kurtosis(net.to_numpy())
    daily_sharpe = stats.sharpe_ratio(net.to_numpy())
    chance = stats.probabilistic_sharpe(daily_sharpe, observations=len(net), skewness=skewness, kurtosis=kurtosis)
    return {
        "sharpe": sharpe(net),
        "sharpe_gross": sharpe(daily.gross),
        "sharpe_cost_x1_5": sharpe(daily.gross - 1.5 * daily.cost),
        "sharpe_double_cost": sharpe(daily.gross - 2 * daily.cost),
        "sharpe_first_half": sharpe(net[:middle]),
        "sharpe_second_half": sharpe(net[middle:]),
        "sharpe_without_best_5_days": sharpe(kept),
        "active_days": float((daily.cost != 0).sum()),
        "p_value": 1.0 - chance,
    }


def failed_gates(m: dict[str, float], gate: dict[str, float]) -> list[str]:
    """What misses ``gate``, whose keys are a measure and ``_min``, or ``p_max``."""
    floors = {k.removesuffix("_min"): v for k, v in gate.items() if k != "p_max"}
    out = [f"{k} {m[k]:.2f} < {v}" for k, v in floors.items() if not m[k] >= v]
    if "p_max" in gate and not m["p_value"] < gate["p_max"]:
        out.append(f"p_value {m['p_value']:.5f} >= {gate['p_max']:.5f}")
    return out


def fail_reason(failed: list[str]) -> str:
    """The key of :data:`FAIL_REASONS` for a failed held-out read; a result too weak comes before the others."""
    gates = {line.split()[0] for line in failed}
    if "p_value" in gates:
        return "too_weak"
    return "cost" if "sharpe_cost_x1_5" in gates else "too_few_days"


def premise(daily: pd.DataFrame, market: pd.Series, rule: dict[str, float]) -> dict[str, Any]:
    """Is the effect there before cost, and could it pay? One of :data:`PREMISES`, with the numbers behind it.

    The effect is the daily gross without what the index itself gave to the position held: being long in a rising market
    is not evidence for an idea. ``needed`` is an effect that pays the cost and leaves ``worthwhile_sharpe``. All numbers
    are Sharpe ratios by the year. ``days_to_tell`` is how many such days show an effect of the size needed with a chance
    of :data:`POWER`; it does not depend on the effect found.
    """
    gross, index = daily.gross.to_numpy(dtype=float), market.reindex(daily.index).fillna(0.0).to_numpy(dtype=float)
    spread = index.var()
    beta = float(((gross - gross.mean()) * (index - index.mean())).mean() / spread) if spread > 0 else 0.0
    effect = gross - beta * index
    year, noise, n = YEAR**0.5, float(effect.std()), len(effect)
    if not noise > 0:
        return {"answer": "cannot_tell", "beta": beta}
    z = float(norm.ppf(rule["confidence"]))
    found, cost = float(effect.mean()) / noise * year, float(daily.cost.mean()) / noise * year
    margin, needed = z * (YEAR / n) ** 0.5, cost + rule["worthwhile_sharpe"]
    there, could_pay = found - margin > 0, found + margin > needed
    answer = {(True, True): "supported", (True, False): "too_small", (False, True): "cannot_tell"}
    return {
        "answer": answer.get((there, could_pay), "refuted"),
        "effect": found,
        "low": found - margin,
        "high": found + margin,
        "needed": needed,
        "beta": beta,
        "days": float(n),
        "days_to_tell": float(math.ceil(YEAR * ((z + float(norm.ppf(POWER))) / needed) ** 2)),
    }


def index_return(store: Store, days: pd.DatetimeIndex, last_day: pd.Timestamp, costs: dict[str, Any]) -> pd.Series:
    """Daily gross of one TXF contract that is always held, rolls included."""
    held = pd.DataFrame({"t": [store.futures("TXF").t.iloc[0]], "instrument": ["TXF"], "qty": [1.0]})
    gross: pd.Series = evaluate(store, held, last_day, costs).daily.gross.reindex(days)
    return gross


def check_lookahead(path: Path, store: Store, trades: pd.DataFrame, cuts: int) -> None:
    """Rerun the strategy knowing only what had happened at some of its own order times; the orders must not change."""
    times = trades.t.drop_duplicates()
    if times.empty:
        raise StrategyError("the strategy sent no order")
    seed = int(hashlib.sha256(path.read_bytes()).hexdigest()[:8], 16)
    for t in times.sample(min(cuts, len(times)), random_state=seed).sort_values():
        again = run_strategy(path, Market(store, t))
        expected = trades[trades.t <= t].reset_index(drop=True)
        if not again.equals(expected):
            both = expected.merge(again, how="outer", indicator=True)
            odd = both[both["_merge"] != "both"].iloc[0]
            raise StrategyError(
                f"look-ahead: with only the bars before {t}, the order {odd.instrument} {odd.qty:+g} at {odd.t} "
                f"{'disappears' if odd['_merge'] == 'left_only' else 'appears'}. An order at t may use bars that start "
                "before t; a normalisation or a last-bar rule that needs later data is the usual cause"
            )


def study(path: Path, mechanism: str, store: Store, ledger: Ledger) -> dict[str, Any]:
    """Judge a strategy on discovery days and record it as a trial, whatever the result."""
    rules, version = load_rules(), judge_digest()
    known = load_mechanisms().get(mechanism)
    if known is None:
        raise Refused(f"unknown mechanism {mechanism!r}: say in {PROGRAM} who misprices what and why, then study it")
    if known["state"] != "open":
        raise Refused(f"{mechanism} is closed: {known['evidence']}")
    code = path.read_text(encoding="utf-8")
    name = hashlib.sha256(code.encode()).hexdigest()[:10]
    span = window(rules, "discovery")
    end = span[1] + pd.Timedelta(hours=14)
    trades = run_strategy(path, Market(store, end))
    check_lookahead(path, store, trades, rules["lookahead_cuts"])
    result = evaluate(store, trades, span[1], rules["costs"])
    measured = measure(result, span)
    failed = failed_gates(measured, rules["discovery_gate"])
    net = (result.daily.gross - result.daily.cost).loc[span[0] : span[1]]
    days = result.daily.loc[span[0] : span[1]]
    said = premise(days, index_return(store, days.index, span[1], rules["costs"]), rules["premise"])
    row: dict[str, Any] = {"event": "study", "study": name, "mechanism": mechanism, "measured": measured, "failed": failed}
    row |= {"judge": version, "premise": said}
    if name not in _studies(ledger.rows(), version):
        ledger.save_study(name, code, net)
        ledger.append(**row)
    years = {str(y): round(sharpe(v), 2) for y, v in net.groupby(net.index.year)}
    return {**row, "years": years, "orders": result.orders, "unfilled": result.unfilled, "late": result.late}


def _studies(rows: list[dict[str, Any]], version: str) -> dict[str, dict[str, Any]]:
    """Studies measured by the judge ``version``, by name."""
    return {r["study"]: r for r in rows if r["event"] == "study" and r["judge"] == version}


def open_heldout(name: str, store: Store, ledger: Ledger) -> dict[str, Any]:
    """Read the held-out days once for a study that passed. The read is recorded first, so a crash still costs it."""
    rules = load_rules()
    changed = judge_changes()
    if changed:
        raise Refused(f"the judge differs from origin/main: {', '.join(changed)}")
    rows = ledger.rows()
    studied = _studies(rows, judge_digest())
    if name not in studied:
        raise Refused(f"no study {name!r} by this version of the judge; run `bars study` on it again")
    if studied[name]["failed"]:
        raise Refused(f"study {name} did not pass the discovery gate: {'; '.join(studied[name]['failed'])}")
    path = ledger.root / "studies" / name / "strategy.py"
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()[:10] != name:
        raise Refused(f"{path} is missing or was changed after the study")

    def spent(now: list[dict[str, Any]]) -> str | None:
        copy = _near_copy(ledger, name, {r["study"] for r in now if r["event"] == "open"}, rules)
        if copy is not None:
            return f"held-out days were already read for this strategy or a near copy ({copy})"
        if reads_left(rules, now) < 1:
            return "the held-out budget is spent; only forward data can decide now"
        return None

    ledger.append(event="open", study=name, mechanism=studied[name]["mechanism"], refuse=spent)
    evidence.record_exploratory_holdout_access(holdout_key="bar_study/2023-01..2026-12", alpha_id=name, run_id=None)
    span = window(rules, "heldout")
    trades = run_strategy(path, Market(store, span[1] + pd.Timedelta(hours=14)))
    measured = measure(evaluate(store, trades, span[1], rules["costs"]), span)
    failed = failed_gates(measured, rules["heldout_gate"])
    row: dict[str, Any] = {"event": "verdict", "study": name, "mechanism": studied[name]["mechanism"], "passed": not failed}
    if failed:
        row["reason"] = fail_reason(failed)
    else:
        row["strong"] = not failed_gates(measured, rules["strong_gate"])
    ledger.append(**row)
    return {**row, "measured": measured} if not failed else row


def _near_copy(ledger: Ledger, name: str, opened: set[str], rules: dict[str, Any]) -> str | None:
    """The opened study whose discovery results are nearly the same as those of ``name`` (or ``name`` itself)."""
    mine = ledger.daily(name)
    for other in sorted(opened):
        if other == name or abs(float(mine.corr(ledger.daily(other)))) >= rules["same_strategy_correlation"]:
            return other
    return None


def reads_left(rules: dict[str, Any], rows: list[dict[str, Any]]) -> int:
    used = len(rules["prior_reads"]) + sum(r["event"] == "open" for r in rows)
    return int(rules["max_reads"]) - used


def _distinct(ledger: Ledger, names: list[str]) -> int:
    return stats.effective_test_count([ledger.daily(n).to_numpy() for n in names]) if names else 0


def status(ledger: Ledger) -> dict[str, Any]:
    """What is still open, computed from the ledger. ``done`` is the only definition of finished."""
    rules, mechanisms, rows = load_rules(), load_mechanisms(), ledger.rows()
    studies = _studies(rows, judge_digest())
    opened = {r["study"] for r in rows if r["event"] == "open"}
    passed = [r["study"] for r in rows if r["event"] == "verdict" and r["passed"]]
    left = reads_left(rules, rows)
    todo: list[str] = []
    for name, row in studies.items():
        copies = [
            o
            for o in opened
            if abs(float(ledger.daily(name).corr(ledger.daily(o)))) >= rules["same_strategy_correlation"]
        ]
        if not row["failed"] and not copies and left > 0:
            todo.append(f"open {name}: passed the discovery gate ({row['mechanism']})")
    for key, mechanism in mechanisms.items():
        if mechanism["state"] != "open":
            continue
        mine = {n: r for n, r in studies.items() if r["mechanism"] == key}
        distinct = _distinct(ledger, list(mine))
        against = [n for n, r in mine.items() if r["premise"]["answer"] in ("refuted", "too_small")]
        need = rules["distinct_studies_to_close"]
        if distinct < need and _distinct(ledger, against) < rules["refuted_studies_to_close"]:
            todo.append(f"study {key}: {distinct} of {need} distinct strategies tried. {mechanism['idea']}")
    changed = judge_changes()
    enough = len(passed) >= rules["target_passes"]
    return {
        "done": not changed and (enough or not todo),
        "passed": passed,
        "studies": len(studies),
        "strong": [r["study"] for r in rows if r["event"] == "verdict" and r.get("strong")],
        "tried": len({r["study"] for r in rows if r["event"] == "study"}),
        "stale_studies": len({r["study"] for r in rows if r["event"] == "study"} - studies.keys()),
        "reads_left": left,
        "todo": [] if enough else todo,
        "judge_changes": changed,
    }
