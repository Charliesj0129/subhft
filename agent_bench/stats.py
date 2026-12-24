"""Compare two conditions on the same tasks, giving every task equal weight.

Reports are descriptive. The decision rule belongs in the experiment plan.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

Row = dict


def _number(value: object, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= maximum:
        raise ValueError(f"expected a score between 0 and {maximum}")
    return float(value)


def solved(row: Row) -> float:
    """Keep a recorded A/B verdict, or use HTB's hidden and regression scores."""
    if row.get("infrastructure"):
        raise ValueError("infrastructure failure has no verdict")
    if "solved" in row:
        if not isinstance(row["solved"], bool):
            raise ValueError("expected a boolean verdict")
        return float(row["solved"])
    parts = row.get("parts")
    if not isinstance(parts, dict):
        raise ValueError("missing HTB scores")
    hidden = _number(parts.get("hidden"), 5)
    regression = _number(parts.get("regression"), 1)
    return float(hidden == 5 and regression == 1)


def auto_score(row: Row) -> float:
    return _number(row.get("auto"), 8)


def by_task(rows: Iterable[Row], cond: str, metric: Callable[[Row], float]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("task"), str) or not row["task"]:
            raise ValueError("each run needs a task")
        condition = row.get("cond", row.get("arm"))
        if not isinstance(condition, str) or not condition:
            raise ValueError("each run needs a task and condition")
        if condition == cond:
            if row.get("infrastructure"):
                raise ValueError("infrastructure failure has no verdict")
            out[row["task"]].append(metric(row))
    return dict(out)


def sign_test(diffs: list[float]) -> float:
    """Two-sided exact binomial p-value on the signs of the non-zero differences."""
    pos, neg = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
    n = pos + neg
    if n == 0:
        return 1.0
    k = min(pos, neg)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2**n
    return min(1.0, 2 * tail)


def _interval(diffs: list[float], n_boot: int, seed: int) -> list[float] | None:
    """Resample task pairs, keeping each task's observed repetitions together."""
    if len(set(diffs)) == 1:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.fmean(rng.choices(diffs, k=len(diffs))) for _ in range(n_boot))
    return [means[int(0.025 * n_boot)], means[int(0.975 * n_boot)]]


def paired(
    rows: Iterable[Row],
    a: str,
    b: str,
    metric: Callable[[Row], float] = solved,
    *,
    n_boot: int = 4000,
    seed: int = 20261221,
) -> dict:
    """Report B minus A. A missing task or repetition invalidates this comparison."""
    if a == b or n_boot < 1:
        raise ValueError("need distinct conditions and a positive bootstrap count")
    rows = list(rows)
    ta, tb = by_task(rows, a, metric), by_task(rows, b, metric)
    if not ta or ta.keys() != tb.keys() or any(len(ta[t]) != len(tb[t]) for t in ta):
        raise ValueError("conditions must cover the same tasks with equal repetitions per pair")
    tasks = sorted(ta)
    left = [statistics.fmean(ta[t]) for t in tasks]
    right = [statistics.fmean(tb[t]) for t in tasks]
    diffs = [y - x for x, y in zip(left, right, strict=True)]
    return {
        "a": a,
        "b": b,
        "tasks": len(tasks),
        "runs": {a: sum(map(len, ta.values())), b: sum(map(len, tb.values()))},
        "mean_a": statistics.fmean(left),
        "mean_b": statistics.fmean(right),
        "effect": statistics.fmean(diffs),
        "wins": sum(d > 0 for d in diffs),
        "ties": diffs.count(0),
        "losses": sum(d < 0 for d in diffs),
        "ci": _interval(diffs, n_boot, seed),
        "sign_p": sign_test(diffs),
        "per_task": dict(zip(tasks, diffs, strict=True)),
    }


def load_rows(paths: list[Path]) -> list[Row]:
    rows = {}
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict | list):
            raise ValueError("expected an HTB score map or an A/B run list")
        for key, row in data.items() if isinstance(data, dict) else enumerate(data):
            if not isinstance(row, dict):
                raise ValueError("expected a score record")
            run = row.get("id", key if isinstance(data, dict) else None)
            if not isinstance(run, str) or not run or run in rows:
                raise ValueError("missing or duplicate run id")
            rows[run] = row
    return list(rows.values())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("a", help="baseline condition")
    parser.add_argument("b", help="candidate condition")
    parser.add_argument("scores", nargs="+", type=Path)
    parser.add_argument("--metric", choices=("solved", "auto"), default="solved")
    args = parser.parse_args(argv)
    metric = solved if args.metric == "solved" else auto_score
    try:
        result = paired(load_rows(args.scores), args.a, args.b, metric)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps({"metric": args.metric, **result}, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
