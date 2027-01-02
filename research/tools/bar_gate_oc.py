"""How often does a gate of the bar study let worthless rules through and stop good ones? Daily results with a known answer.

python -m research.tools.bar_gate_oc [--draws 20000] [--out FILE.json]

A family is a shape of daily results; its true Sharpe after cost is given. TRUE families earn it in both periods. FALSE ones
do not earn it where it counts. The measures are those of ``judge.measure``, for many draws at once. A rule reaches forward testing when
it passes the discovery gate and, on other days, the held-out gate. The decision rule is in docs/adr/012_bar_study_gate_levels.md.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np
from scipy.stats import norm

DISCOVERY, HELDOUT, YEAR = 1375, 970, 250
READS_LEFT, VARIANTS = 26, 20
SIZES = (0.0, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0)
LIMITS = {"break_even": 0.002, "overfit": 0.3 / READS_LEFT, "cost_understated": 0.05, "dead_after": 0.02}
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


def overfit(rng: np.random.Generator, draws: int) -> Draw:
    """The best of VARIANTS rules that earn exactly their cost, on the days used to choose it."""
    gross, cost = draw(rng, TRUE["steady"], 0.0, draws * VARIANTS, DISCOVERY)
    best = sharpe(gross - cost).reshape(draws, VARIANTS).argmax(axis=1) + np.arange(draws) * VARIANTS
    return gross[best], cost[best]


def windfall(rng: np.random.Generator, draws: int) -> Draw:
    gross, cost = draw(rng, TRUE["steady"], 0.0, draws, DISCOVERY)
    gross[:, rng.choice(DISCOVERY, 4, replace=False)] += 40.0
    return gross, cost


def crash_to_come(rng: np.random.Generator, draws: int, days: int) -> Draw:
    """Earns 1.5 a year on quiet days and gives all of it back in a crash that comes once in 1000 days on average."""
    gross, cost = draw(rng, TRUE["steady"], 1.5, draws, days)
    return gross - (rng.random((draws, days)) < 1e-3) * (1.5 / YEAR**0.5) * 1000, cost


def false_families(rng: np.random.Generator, draws: int) -> dict[str, tuple[Draw, Draw]]:
    """Discovery and held-out days of rules that should not reach forward testing."""
    steady, costly = TRUE["steady"], Shape(3.25)

    def nothing() -> Draw:
        return draw(rng, steady, 0.0, draws, HELDOUT)

    return {
        "no_effect": tuple(draw(rng, steady, -steady.cost, draws, d) for d in (DISCOVERY, HELDOUT)),
        "break_even": (draw(rng, steady, 0.0, draws, DISCOVERY), nothing()),
        "overfit": (overfit(rng, draws // 10), nothing()),
        "cost_understated": tuple(draw(rng, costly, 1.0, draws, d) for d in (DISCOVERY, HELDOUT)),
        "dead_after": (draw(rng, steady, 2.0, draws, DISCOVERY), nothing()),
        "windfall": (windfall(rng, draws), nothing()),
        "crash_to_come": tuple(crash_to_come(rng, draws, d) for d in (DISCOVERY, HELDOUT)),
    }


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

    def __init__(self, draws: int, seed: int = 20270103) -> None:
        rng = np.random.default_rng(seed)
        self.false: Measured = {k: (measure(*a), measure(*b)) for k, (a, b) in false_families(rng, draws).items()}
        few = max(500, draws // 5)
        self.true: dict[float, Measured] = {}
        for size in SIZES:
            self.true[size] = {
                k: (measure(*draw(rng, s, size, few, DISCOVERY)), measure(*draw(rng, s, size, few, HELDOUT)))
                for k, s in (TRUE | {"very_quick": Shape(3.25)}).items()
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


def grid() -> list[tuple[Gate, Gate]]:
    stress: list[Gate] = [{"cost_2.0": 0.5}, {"cost_2.0": 0.0}, {"cost_1.5": 0.0}]
    floors = itertools.product((0.5, 0.75, 1.0), stress)
    first = [{"sharpe": s, **c, "active": 60} for s, c in floors]
    second = [{"cost_1.5": 0.0, "active": 30, "p": p} for p in (0.05 / 40, 0.0025, 0.005, 0.01, 0.02)]
    return list(itertools.product(first, second))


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
    for label, row in (("old", old), ("new", best)):
        if row:
            out(f"{label}: {json.dumps(row)}")
    return {"draws": draws, "old": old, "drop": drop, "grid": tried, "best": best}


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
