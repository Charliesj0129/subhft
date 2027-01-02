"""How often does a gate of the bar study pass worthless rules and stop good ones? Daily results with a known answer.

python -m research.tools.bar_gate_oc [--draws 20000] [--out FILE.json]

A family is a shape of daily results; its true Sharpe after cost is given. TRUE families earn it in both periods. FALSE
ones do not earn it where it counts. The measures are those of ``judge.measure``, for many draws at once. A rule reaches
forward testing when it passes the discovery gate and, on other days, the held-out gate. The decision rule is in
docs/adr/012_bar_study_gate_levels.md.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
import pandas as pd
from scipy.stats import norm

from research.bar_study import judge

DISCOVERY, HELDOUT, YEAR = 1375, 970, 250
READS_LEFT, VARIANTS, CHUNK = 26, 20, 1000
SIZES = (0.0, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0)
LIMITS = {
    "break_even": 0.002,
    "overfit": 0.3 / READS_LEFT,
    "cost_understated": 0.05,
    "dead_after": 0.02,
    "few_trades": 0.002,
}
Draw = tuple[np.ndarray, np.ndarray]
Gate = dict[str, float]


class Shape(NamedTuple):
    """Cost as a Sharpe ratio, share of days traded, and the noise of a traded day."""

    cost: float
    active: float = 1.0
    noise: str = "normal"


TRUE = {
    "steady": Shape(0.6),
    "swing": Shape(0.06),
    "quick": Shape(1.5),
    "rare": Shape(0.3, active=0.05),
    "fat_tails": Shape(0.6, noise="t3"),
    "few_big_wins": Shape(0.3, noise="right"),
    "few_big_losses": Shape(0.6, noise="left"),
}
VERY_QUICK = {"very_quick": Shape(3.25)}
OLD_DISCOVERY = {
    "sharpe": 1.0,
    "cost_2.0": 0.5,
    "first_half": 0.0,
    "second_half": 0.0,
    "without_best_5": 0.0,
    "active": 60,
}
OLD_HELDOUT = {"sharpe": 1.5, "cost_2.0": 0.0, "active": 30, "p": 0.05 / 40}


def noise(rng: np.random.Generator, kind: str, size: tuple[int, int]) -> np.ndarray:
    if kind == "t3":
        return np.clip(rng.standard_t(3, size), -30, 30) / 3**0.5
    if kind in ("right", "left"):
        side = 1.0 if kind == "right" else -1.0
        return side * (rng.gamma(0.5, 1.0, size) - 0.5) / 0.5**0.5
    return rng.standard_normal(size)


def draw(rng: np.random.Generator, shape: Shape, sharpe: float, draws: int, days: int) -> Draw:
    """Gross and cost of each day, in units of the spread of a traded day, for a true Sharpe after cost."""
    traded = rng.random((draws, days)) < shape.active
    unit = (shape.active / YEAR) ** 0.5 / shape.active
    cost = np.where(traded, shape.cost * unit, 0.0)
    return np.where(traded, noise(rng, shape.noise, (draws, days)) + (sharpe + shape.cost) * unit, 0.0), cost


def sharpe(x: np.ndarray) -> np.ndarray:
    spread = x.std(axis=1)
    return np.divide(x.mean(axis=1), spread, out=np.zeros(len(x)), where=spread > 0) * YEAR**0.5


def without_best(net: np.ndarray, count: int) -> np.ndarray:
    kept = net.copy()
    np.put_along_axis(kept, np.argpartition(net, -count, axis=1)[:, -count:], 0.0, axis=1)
    return sharpe(kept)


def measure(gross: np.ndarray, cost: np.ndarray) -> dict[str, np.ndarray]:
    net = gross - cost
    days = net.shape[1]
    each = sharpe(net) / YEAR**0.5
    z = (net - net.mean(axis=1, keepdims=True)) / np.maximum(net.std(axis=1, keepdims=True), 1e-12)
    skew, kurtosis = (z**3).mean(axis=1), (z**4).mean(axis=1)
    error = np.sqrt(np.maximum(1e-12, (1 - skew * each + (kurtosis - 1) / 4 * each**2) / (days - 1)))
    return {
        "sharpe": each * YEAR**0.5,
        "cost_1.5": sharpe(gross - 1.5 * cost),
        "cost_2.0": sharpe(gross - 2 * cost),
        "first_half": sharpe(net[:, : days // 2]),
        "second_half": sharpe(net[:, days // 2 :]),
        "without_best_5": without_best(net, 5),
        "active": (cost != 0).sum(axis=1).astype(float),
        "p": norm.sf(each / error),
    }


def passes(found: dict[str, np.ndarray], gate: Gate) -> np.ndarray:
    ok = np.ones(len(found["p"]), dtype=bool)
    for name, floor in gate.items():
        ok &= found[name] < floor if name == "p" else found[name] >= floor
    return ok


def overfit(rng: np.random.Generator, draws: int, days: int) -> Draw:
    """The best of VARIANTS rules that earn exactly their cost, on the days used to choose it."""
    gross, cost = draw(rng, TRUE["steady"], 0.0, draws * VARIANTS, days)
    best = sharpe(gross - cost).reshape(draws, VARIANTS).argmax(axis=1) + np.arange(draws) * VARIANTS
    return gross[best], cost[best]


def windfall(rng: np.random.Generator, draws: int, days: int) -> Draw:
    gross, cost = draw(rng, TRUE["steady"], 0.0, draws, days)
    gross[:, rng.choice(days, 4, replace=False)] += 40.0
    return gross, cost


def crash_to_come(rng: np.random.Generator, draws: int, days: int) -> Draw:
    """Earns 1.5 a year on quiet days and gives all of it back in a crash that comes once in 1000 days on average."""
    gross, cost = draw(rng, TRUE["steady"], 1.5, draws, days)
    return gross - (rng.random((draws, days)) < 1e-3) * (1.5 / YEAR**0.5) * 1000, cost


def few_trades(rng: np.random.Generator, draws: int, days: int) -> Draw:
    """Twenty trades in five years and a half, rare heavy losses, and nothing earned on average."""
    return draw(rng, Shape(0.1, active=20 / DISCOVERY, noise="left"), 0.0, draws, days)


def nothing(rng: np.random.Generator, draws: int, days: int) -> Draw:
    return draw(rng, TRUE["steady"], 0.0, draws, days)


def no_effect(rng: np.random.Generator, draws: int, days: int) -> Draw:
    return draw(rng, TRUE["steady"], -TRUE["steady"].cost, draws, days)


def cost_understated(rng: np.random.Generator, draws: int, days: int) -> Draw:
    return draw(rng, Shape(3.25), 1.0, draws, days)


def worked_once(rng: np.random.Generator, draws: int, days: int) -> Draw:
    return draw(rng, TRUE["steady"], 2.0, draws, days)


FALSE: dict[str, tuple[Callable[..., Draw], Callable[..., Draw]]] = {
    "no_effect": (no_effect, no_effect),
    "break_even": (nothing, nothing),
    "overfit": (overfit, nothing),
    "cost_understated": (cost_understated, cost_understated),
    "dead_after": (worked_once, nothing),
    "windfall": (windfall, nothing),
    "few_trades": (few_trades, few_trades),
    "crash_to_come": (crash_to_come, crash_to_come),
}


def measured(family: str, size: float | None, days: int, draws: int, seed: int) -> dict[str, np.ndarray]:
    """One family in one period. ``size`` is the true Sharpe of a TRUE family, None for a FALSE one."""
    rng = np.random.default_rng([seed, sum(map(ord, family)), days, int(100 * (size or 0))])
    parts = []
    for _ in range(max(1, draws // CHUNK)):
        if size is None:
            parts.append(measure(*FALSE[family][days == HELDOUT](rng, CHUNK, days)))
        else:
            parts.append(measure(*draw(rng, (TRUE | VERY_QUICK)[family], size, CHUNK, days)))
    return {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}


Measured = dict[str, tuple[dict[str, np.ndarray], dict[str, np.ndarray]]]


def chance(worlds: Measured, discovery: Gate, heldout: Gate) -> dict[str, float]:
    """Share that passes both periods; they are independent, so the two shares multiply."""
    return {k: float(passes(a, discovery).mean() * passes(b, heldout).mean()) for k, (a, b) in worlds.items()}


def at_80(sizes: Sequence[float], share: Sequence[float]) -> float:
    for i in range(1, len(sizes)):
        if share[i] >= 0.8 > share[i - 1]:
            return sizes[i - 1] + (0.8 - share[i - 1]) / (share[i] - share[i - 1]) * (sizes[i] - sizes[i - 1])
    return float("inf")


class Worlds:
    """Every family measured once, so that all gates see the same draws."""

    def __init__(self, draws: int, seed: int = 20270103, jobs: int = 4) -> None:
        few = max(CHUNK, draws // 5)
        periods = (DISCOVERY, HELDOUT)
        with ProcessPoolExecutor(jobs) as pool:

            def ask(family: str, size: float | None, n: int) -> list[Any]:
                return [pool.submit(measured, family, size, d, n, seed) for d in periods]

            false = {k: ask(k, None, max(CHUNK, draws // 10) if k == "overfit" else draws) for k in FALSE}
            true = {s: {k: ask(k, s, few) for k in TRUE | VERY_QUICK} for s in SIZES}
            self.false: Measured = {k: (a.result(), b.result()) for k, (a, b) in false.items()}
            self.true: dict[float, Measured] = {
                s: {k: (a.result(), b.result()) for k, (a, b) in w.items()} for s, w in true.items()
            }

    def score(self, discovery: Gate, heldout: Gate) -> dict[str, Any]:
        curves = {size: chance(w, discovery, heldout) for size, w in self.true.items()}
        need = {k: at_80(SIZES, [curves[s][k] for s in SIZES]) for k in (*TRUE, "very_quick")}
        false = chance(self.false, discovery, heldout)
        return {
            "need": need,
            "need_mean": float(np.mean([need[k] for k in TRUE])),
            "false": false,
            "within_limits": all(false[k] <= v for k, v in LIMITS.items()),
            "pass_at": {s: float(np.mean([curves[s][k] for k in TRUE])) for s in (0.5, 1.0, 1.5, 2.0)},
        }


NAMES = {"sharpe": "sharpe", "sharpe_cost_x1_5": "cost_1.5", "sharpe_double_cost": "cost_2.0", "active_days": "active"}


def shipped(block: str) -> Gate:
    """A gate of rules.yaml in the names of this file."""
    gate = judge.load_rules()[block]
    return {"p" if k == "p_max" else NAMES[k.removesuffix("_min")]: float(v) for k, v in gate.items()}


def premise_errors(draws: int, seed: int = 20270103) -> dict[str, dict[str, float]]:
    """Shares of wrong answers of ``judge.premise``, with half a contract of the index held all the time."""
    rule = judge.load_rules()["premise"]
    days = pd.RangeIndex(DISCOVERY)
    out = {}
    for number, (family, shape) in enumerate(TRUE.items()):
        rng = np.random.default_rng([seed, number])
        said: dict[str, list[str]] = {"nothing": [], "worth_having": []}
        for _ in range(draws):
            market = pd.Series(rng.standard_normal(DISCOVERY) + 0.05, days)
            for name, size in (("nothing", -shape.cost), ("worth_having", rule["worthwhile_sharpe"])):
                gross, cost = (x[0] for x in draw(rng, shape, size, 1, DISCOVERY))
                daily = pd.DataFrame({"gross": gross + 0.5 * shape.active * market, "cost": cost}, days)
                said[name].append(judge.premise(daily, market, rule)["answer"])
        nothing, worth = (pd.Series(said[k]) for k in ("nothing", "worth_having"))
        out[family] = {
            "nothing_but_supported": float(nothing.eq("supported").mean()),
            "nothing_and_refuted": float(nothing.eq("refuted").mean()),
            "worth_having_but_refuted": float(worth.isin(["refuted", "too_small"]).mean()),
            "worth_having_and_supported": float(worth.eq("supported").mean()),
        }
    return out


def grid() -> list[tuple[Gate, Gate]]:
    stress: list[Gate] = [{"cost_2.0": 0.5}, {"cost_2.0": 0.0}, {"cost_1.5": 0.0}]
    first = [{"sharpe": s, **c, "active": n} for s, c, n in itertools.product((0.5, 0.75, 1.0), stress, (20, 30, 60))]
    second = [{"cost_1.5": 0.0, "p": p} for p in (0.05 / 40, 0.0025, 0.005, 0.01, 0.02)]
    return [(a, {**b, "active": a["active"] / 2}) for a, b in itertools.product(first, second)]


def report(draws: int, out: Callable[[str], Any]) -> dict[str, Any]:
    worlds = Worlds(draws)
    old = worlds.score(OLD_DISCOVERY, OLD_HELDOUT)
    drop = {}
    for name in OLD_DISCOVERY:
        less = worlds.score({k: v for k, v in OLD_DISCOVERY.items() if k != name}, OLD_HELDOUT)
        rise = max(less["false"][k] - old["false"][k] for k in old["false"])
        drop[name] = {"largest_rise_of_false": rise, "redundant": rise < 0.001, "need_mean": less["need_mean"]}
        out(f"without {name:15s} false rises by at most {rise:.4%}, 80% needs {less['need_mean']:.2f}")
    for name in OLD_HELDOUT:
        less = worlds.score(OLD_DISCOVERY, {k: v for k, v in OLD_HELDOUT.items() if k != name})
        drop[f"heldout {name}"] = {"need_mean": less["need_mean"], "false": less["false"]}
        out(f"without held-out {name:9s} 80% needs {less['need_mean']:.2f}, overfit {less['false']['overfit']:.4%}")
    tried = [{"discovery": a, "heldout": b, **worlds.score(a, b)} for a, b in grid()]
    allowed = [t for t in tried if t["within_limits"]]
    best = min(allowed, key=lambda t: t["need_mean"]) if allowed else None
    rules = {k: worlds.score(shipped("discovery_gate"), shipped(k)) for k in ("heldout_gate", "strong_gate")}
    for label, row in (("old", old), ("chosen", best), *rules.items()):
        if row:
            out(f"{label}: {json.dumps(row)}")
    answers = premise_errors(max(200, draws // 20))
    for family, shares in answers.items():
        out(f"premise {family}: {json.dumps(shares)}")
    return {"draws": draws, "old": old, "drop": drop, "grid": tried, "best": best, "rules": rules, "premise": answers}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--draws", type=int, default=20000)
    p.add_argument("--out", type=Path)
    a = p.parse_args(argv)
    found = report(a.draws, lambda line: sys.stdout.write(line + "\n"))
    if a.out:
        a.out.write_text(json.dumps(found, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
