"""Synthetic maker backtest results with a known edge (spec ``judge_oc_v1``).

Spec loading, the trip-level generative model and the result payload the strict
Gate C judge is fed. Offline research code: floats are fine here.

Every world is a pure function of (spec seed, experiment name, class or case,
days, world/project index, variant index); nothing here reads a clock or a global
random state. Worlds are built at the round-trip level, after any simulator.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import yaml

SCHEMA = "capability_judge_oc.v1"
EXPERIMENTS = ("single_submission", "selection_on_null", "pathological_null")
CALENDAR_START = date(2025, 1, 2)
TRADING_DAYS_PER_YEAR = 252.0
# Held neutral and identical in every class (spec world: comment).
ADVERSE_FILL_PCT = 0.30


class SpecError(ValueError):
    """The spec file cannot be implemented as written."""


@dataclass(frozen=True)
class ClassSpec:
    name: str
    edge_pts: float
    trip_sd_pts: float
    trips_per_day: float

    @property
    def positive_edge(self) -> bool:
        return self.edge_pts > 0.0


@dataclass(frozen=True)
class Spec:
    path: Path
    sha256: str
    id: str
    profile: str
    strategy_type: str
    student_t_df: float
    cost_pts_per_trip: float
    classes: dict[str, ClassSpec]
    reference_days: int
    seed: int
    experiments: dict[str, dict[str, Any]]
    metrics: dict[str, Any]


@dataclass(frozen=True)
class Trips:
    """Round trips in day order: ``counts[d]`` trips on day d, net PnL pts per trip."""

    counts: np.ndarray
    pnl: np.ndarray


def solve_trip_sd(edge_pts: float, sharpe_annual: float, trips_per_day: float) -> float:
    """Spec formula: trip_sd^2 = edge^2 * (trips_per_day * 252 / sharpe^2 - 1)."""
    ratio = trips_per_day * TRADING_DAYS_PER_YEAR / sharpe_annual**2 - 1.0
    if edge_pts == 0.0 or ratio <= 0.0:
        raise SpecError(f"sharpe_annual={sharpe_annual} is unreachable with edge_pts={edge_pts}")
    return abs(edge_pts) * math.sqrt(ratio)


def _name(key: Any) -> str:
    """YAML reads an unquoted ``null`` (the null class) as None; the spec means the name "null"."""
    return "null" if key is None else str(key)


def _class_spec(name: str, body: Any) -> ClassSpec:
    if not isinstance(body, dict):
        raise SpecError(f"class {name!r}: expected a mapping")
    for key in ("edge_pts", "trips_per_day"):
        if key not in body:
            raise SpecError(f"class {name!r}: missing field {key!r}")
    if ("trip_sd_pts" in body) == ("sharpe_annual" in body):
        raise SpecError(f"class {name!r}: give exactly one of trip_sd_pts / sharpe_annual")
    edge, lam = float(body["edge_pts"]), float(body["trips_per_day"])
    if lam <= 0:
        raise SpecError(f"class {name!r}: trips_per_day must be > 0")
    sd = float(body["trip_sd_pts"]) if "trip_sd_pts" in body else solve_trip_sd(edge, float(body["sharpe_annual"]), lam)
    if sd <= 0:
        raise SpecError(f"class {name!r}: trip_sd_pts must be > 0")
    return ClassSpec(name=name, edge_pts=edge, trip_sd_pts=sd, trips_per_day=lam)


def _check_experiments(experiments: Any, classes: dict[str, ClassSpec]) -> dict[str, dict[str, Any]]:
    if not isinstance(experiments, dict) or set(experiments) - set(EXPERIMENTS):
        raise SpecError(f"experiments must be a mapping over {EXPERIMENTS}")
    experiments = {k: dict(v) if isinstance(v, dict) else v for k, v in experiments.items()}
    for name, body in experiments.items():
        if not isinstance(body, dict) or not body.get("days"):
            raise SpecError(f"experiment {name!r}: missing days")
        cls = body.get("classes")
        if isinstance(cls, list):
            cls = body["classes"] = [_name(c) for c in cls]
        if cls not in (None, "all") and not (isinstance(cls, list) and set(cls) <= set(classes)):
            raise SpecError(f"experiment {name!r}: classes must be 'all' or a list of declared classes")
    for case, body in (experiments.get("pathological_null") or {}).get("cases", {}).items():
        if body.get("base_class") not in classes or ("jackpot_pts" in body) == ("overlap" in body):
            raise SpecError(f"case {case!r}: needs a declared base_class and exactly one of jackpot_pts / overlap")
        if case in classes:
            raise SpecError(f"case {case!r} collides with a class name")
    return experiments


def load_spec(path: str | Path) -> Spec:
    """Read and validate a ``capability_judge_oc.v1`` spec; raises ``SpecError``."""
    p = Path(path)
    raw = p.read_bytes()
    body = yaml.safe_load(raw)
    if not isinstance(body, dict) or body.get("schema") != SCHEMA:
        raise SpecError(f"{p}: schema must be {SCHEMA!r}")
    judge, world = body.get("judge") or {}, body.get("world") or {}
    try:
        profile, strategy_type = str(judge["profile"]), str(judge["strategy_type"])
        df, cost = float(world["student_t_df"]), float(world["cost_pts_per_trip"])
        seed, reference_days = int(body["seed"]), int(body["reference_days"])
        spec_id, raw_classes = str(body["id"]), body["classes"]
    except KeyError as exc:
        raise SpecError(f"{p}: missing field {exc.args[0]!r}") from exc
    if df <= 2.0:
        raise SpecError("student_t_df must be > 2 (unit-variance standardization)")
    if not isinstance(raw_classes, dict) or not raw_classes:
        raise SpecError(f"{p}: classes must be a non-empty mapping")
    classes = {_name(n): _class_spec(_name(n), b) for n, b in raw_classes.items()}
    return Spec(
        path=p,
        sha256=hashlib.sha256(raw).hexdigest(),
        id=spec_id,
        profile=profile,
        strategy_type=strategy_type,
        student_t_df=df,
        cost_pts_per_trip=cost,
        classes=classes,
        reference_days=reference_days,
        seed=seed,
        experiments=_check_experiments(body.get("experiments"), classes),
        metrics=body.get("metrics") or {},
    )


def _h64(text: str) -> int:
    """First 64 bits of sha256 (Python ``hash()`` is salted per process)."""
    return int.from_bytes(hashlib.sha256(text.encode("utf-8")).digest()[:8], "big")


def world_rng(
    seed: int, experiment: str, class_or_case: str, days: int, index: int, variant: int = 0
) -> np.random.Generator:
    key = [int(seed), _h64(experiment), _h64(class_or_case), int(days), int(index), int(variant)]
    return np.random.default_rng(np.random.SeedSequence(key))


def draw_trips(cls: ClassSpec, days: int, rng: np.random.Generator, student_t_df: float) -> Trips:
    """trips/day ~ max(1, Poisson); trip net = edge + sd * unit-variance Student-t(df)."""
    counts = np.maximum(1, rng.poisson(cls.trips_per_day, size=days)).astype(np.int64)
    t = rng.standard_t(student_t_df, size=int(counts.sum())) / math.sqrt(student_t_df / (student_t_df - 2.0))
    return Trips(counts=counts, pnl=cls.edge_pts + cls.trip_sd_pts * t)


def add_jackpot(trips: Trips, rng: np.random.Generator, jackpot_pts: float) -> Trips:
    """One extra trip of +jackpot_pts, last trip of a uniformly random day."""
    day = int(rng.integers(len(trips.counts)))
    counts = trips.counts.copy()
    counts[day] += 1
    end = int(trips.counts[: day + 1].sum())
    return Trips(counts=counts, pnl=np.insert(trips.pnl, end, float(jackpot_pts)))


def smooth_overlap(trips: Trips, window: int) -> Trips:
    """Trailing moving sum over the trip sequence, each element rescaled by 1/sqrt(terms summed).

    Every trip keeps the original per-trip variance (the first ``window - 1`` trips
    sum fewer terms); the mean stays 0 for a null base; lag-1 autocorrelation of
    the stationary part is (window - 1) / window.
    """
    csum = np.concatenate(([0.0], np.cumsum(trips.pnl)))
    k = np.arange(1, len(trips.pnl) + 1)
    lo = np.maximum(0, k - int(window))
    return Trips(counts=trips.counts, pnl=(csum[k] - csum[lo]) / np.sqrt(k - lo))


@lru_cache(maxsize=16)
def calendar(days: int) -> tuple[str, ...]:
    """Consecutive Monday-Friday ISO dates starting 2025-01-02."""
    out: list[str] = []
    d = CALENDAR_START
    while len(out) < days:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return tuple(out)


def build_payload(trips: Trips, days: int, cost_pts_per_trip: float, label: str) -> dict[str, Any]:
    """The result dict the judge reads; every field derives from the trips (spec world: comment)."""
    counts, pnl = trips.counts, trips.pnl
    starts = np.concatenate(([0], np.cumsum(counts)[:-1]))
    day_pnl = np.add.reduceat(pnl, starts).tolist()
    wins = np.add.reduceat((pnl > 0.0).astype(np.int64), starts).tolist()
    rows = [
        {
            "date": d,
            "pnl_pts": p,
            "gross_pts": p + cost_pts_per_trip * n,
            "fills": 2 * n,
            "trips": n,
            "wins": w,
            "final_pos": 0,
            "residual_mtm_pts": 0.0,
            "residual_qty": 0,
            "abs_residual_qty": 0,
            "mark_method": "settlement",
        }
        for d, p, n, w in zip(calendar(days), day_pnl, counts.tolist(), wins, strict=True)
    ]
    total, n_fills = float(pnl.sum()), 2 * int(counts.sum())
    return {
        "run_id": "",  # empty: the judge's optional audit writer skips runs without an id
        "config_hash": "",
        "instrument": "SYNTHETIC",
        "strategy_name": label,
        "engine": "synthetic_round_trips",
        "queue_model": "none",
        "calibration_profile_id": "uncalibrated",
        "data_source": "synthetic",
        "latency_profile": "none",
        "pnl_pts": total,
        "n_fills": n_fills,
        "n_trading_days": days,
        "equity_curve": None,
        "pnl_per_fill": total / n_fills,
        "adverse_fill_pct": ADVERSE_FILL_PCT,
        "fill_rate_per_day": n_fills / days,
        "daily_pnl": rows,
        "trade_pnl": pnl.tolist(),
    }
