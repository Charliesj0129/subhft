"""Gates, look-ahead check, ledger and the completion rule.

Two properties do the work:

* Held-out days are a budget, not a single shot. At most ``max_reads`` strategies are ever read there and each must
  reach p < family_error / max_reads. A failed read answers FAIL and one of :data:`FAIL_REASONS`,
  never a number, so the next hypothesis cannot be fitted to it.
* Whether research is finished is computed from what was tried, not stated by whoever did the work.

An account that can edit this repository and read the store can bypass both. Results count only when the judge is
identical to origin/main (:func:`judge_changes`) and can be repeated from a clean checkout.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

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
FAIL_REASONS = {
    "too_weak": "on the held-out days it is below the Sharpe floor or within what luck gives; not proof it is worthless, "
    "only new data can decide",
    "cost": "it does not survive doubled costs",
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

    def append(self, **row: Any) -> None:
        """Extend the record; an edited one is refused."""
        self.rows()
        self.root.mkdir(parents=True, exist_ok=True)
        lines = self.path.read_text().splitlines() if self.path.exists() else []
        previous = hashlib.sha256(lines[-1].encode()).hexdigest() if lines else ""
        with self.path.open("a", encoding="utf-8") as fh:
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
        "sharpe_double_cost": sharpe(daily.gross - 2 * daily.cost),
        "sharpe_first_half": sharpe(net[:middle]),
        "sharpe_second_half": sharpe(net[middle:]),
        "sharpe_without_best_5_days": sharpe(kept),
        "active_days": float((daily.cost != 0).sum()),
        "p_value": 1.0 - chance,
    }


def failed_gates(m: dict[str, float], gate: dict[str, float], *, p_max: float | None = None) -> list[str]:
    checks = {
        "sharpe": gate["sharpe_min"],
        "sharpe_double_cost": gate["sharpe_double_cost_min"],
        "sharpe_first_half": gate.get("each_half_sharpe_min"),
        "sharpe_second_half": gate.get("each_half_sharpe_min"),
        "sharpe_without_best_5_days": gate.get("sharpe_without_best_5_days_min"),
        "active_days": gate["active_days_min"],
    }
    out = [f"{k} {m[k]:.2f} < {v}" for k, v in checks.items() if v is not None and not m[k] >= v]
    if p_max is not None and not m["p_value"] < p_max:
        out.append(f"p_value {m['p_value']:.5f} >= {p_max:.5f}")
    return out


def fail_reason(failed: list[str]) -> str:
    """The key of :data:`FAIL_REASONS` for a failed held-out read; a result too weak comes before the others."""
    gates = {line.split()[0] for line in failed}
    if gates & {"sharpe", "p_value"}:
        return "too_weak"
    return "cost" if "sharpe_double_cost" in gates else "too_few_days"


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
    row = {"event": "study", "study": name, "mechanism": mechanism, "measured": measured, "failed": failed}
    row["judge"] = version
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
    copy = _near_copy(ledger, name, {r["study"] for r in rows if r["event"] == "open"}, rules)
    if copy is not None:
        raise Refused(f"held-out days were already read for this strategy or a near copy ({copy})")
    if reads_left(rules, rows) < 1:
        raise Refused("the held-out budget is spent; only forward data can decide now")
    path = ledger.root / "studies" / name / "strategy.py"
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()[:10] != name:
        raise Refused(f"{path} is missing or was changed after the study")

    ledger.append(event="open", study=name, mechanism=studied[name]["mechanism"])
    evidence.record_exploratory_holdout_access(holdout_key="bar_study/2023-01..2026-12", alpha_id=name, run_id=None)
    span = window(rules, "heldout")
    trades = run_strategy(path, Market(store, span[1] + pd.Timedelta(hours=14)))
    measured = measure(evaluate(store, trades, span[1], rules["costs"]), span)
    gate = rules["heldout_gate"]
    failed = failed_gates(measured, gate, p_max=gate["family_error"] / gate["max_reads"])
    row = {"event": "verdict", "study": name, "mechanism": studied[name]["mechanism"], "passed": not failed}
    if failed:
        row["reason"] = fail_reason(failed)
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
    return int(rules["heldout_gate"]["max_reads"]) - used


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
        mine = [ledger.daily(n).to_numpy() for n, r in studies.items() if r["mechanism"] == key]
        distinct = stats.effective_test_count(mine) if mine else 0
        need = rules["distinct_studies_to_close"]
        if distinct < need:
            todo.append(f"study {key}: {distinct} of {need} distinct strategies tried. {mechanism['idea']}")
    changed = judge_changes()
    enough = len(passed) >= rules["target_passes"]
    return {
        "done": not changed and (enough or not todo),
        "passed": passed,
        "studies": len(studies),
        "stale_studies": len({r["study"] for r in rows if r["event"] == "study"} - studies.keys()),
        "reads_left": left,
        "todo": [] if enough else todo,
        "judge_changes": changed,
    }
