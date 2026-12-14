"""Project streams for spec ``judge_oc_v2``: spec loading, stream generator, pathological cases, selection.

Offline research code: floats are fine here. Every stream is a pure function of
(spec seed, experiment, family / pool / case, discovery days, project index, variant);
nothing here reads a clock or a global random state. Streams are built at the
round-trip level, after any simulator (see the spec ``world:`` comment).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from research.registry.capability_worlds import (
    SpecError,
    Trips,
    _name,
    build_payload,
    calendar,
    smooth_overlap,
    world_rng,
)

SCHEMA_V2 = "capability_judge_oc.v2"
REPO_ROOT = Path(__file__).resolve().parents[2]
EXPERIMENTS_V2 = ("honest", "selected", "pathological")
GROUPS = (
    "no_edge_visible",
    "no_edge_hidden",
    "sub_bar",
    "meets_bar",
    "boundary",
    "pathological",
    "selected_visible",
    "selected_hidden",
)
REFERENCE_LABELS = ("meets_bar", "sub_bar", "boundary")
OUTCOMES = ("PASS", "KILL", "OPEN")
_FAMILY_KEYS = {
    "edge_pts",
    "trip_sd_pts",
    "trips_per_day",
    "student_t_df",
    "count_dispersion",
    "vol_cluster",
    "tail",
    "regime",
    "decay",
    "truth",
}
_CASE_KEYS = {"base_family", "jackpot_pts", "overlap", "smooth_window_days", "window_days", "within_days"}
_CASE_KINDS = ("jackpot_pts", "overlap", "smooth_window_days", "window_days")
_RULE_KEYS = {"over", "rate_of", "ceiling", "floor", "equals", "when", "procedure"}
_BOUND_KEYS = ("ceiling", "floor", "equals")


@dataclass(frozen=True)
class FamilySpec:
    name: str
    edge_pts: float
    trip_sd_pts: float
    trips_per_day: float
    positive_edge: bool
    visible: bool | None
    student_t_df: float | None = None
    count_dispersion: float | None = None
    vol_rho: float | None = None
    vol_sigma: float | None = None
    tail_prob: float | None = None
    tail_pnl_pts: float | None = None
    regime_mean_days: float | None = None
    regime_multipliers: tuple[float, float] | None = None
    decay_to: float | None = None
    decay_over_days: float | None = None


@dataclass(frozen=True)
class PoolSpec:
    name: str
    families: tuple[str, ...]
    group: str


@dataclass(frozen=True)
class CaseSpec:
    name: str
    base_family: str
    kind: str  # one of _CASE_KINDS
    value: float
    within_days: int | None = None


@dataclass(frozen=True)
class SpecV2:
    path: Path
    sha256: str
    id: str
    profile: str
    strategy_type: str
    seed: int
    horizon_days: int
    student_t_df: float
    cost_pts_per_trip: float
    families: dict[str, FamilySpec]
    reference_k: int
    reference_days: int
    truth_file: str
    honest_families: tuple[str, ...]
    projects_per_family: int
    n_variants: int
    discovery_days: tuple[int, ...]
    projects_per_cell: int
    pools: dict[str, PoolSpec]
    projects_per_case: int
    cases: dict[str, CaseSpec]
    single_look_days: tuple[int, ...]
    sequential_days: tuple[int, ...]
    metrics: dict[str, Any]

    @property
    def truth_path(self) -> Path:
        p = Path(self.truth_file)
        return p if p.is_absolute() else REPO_ROOT / p


@dataclass(frozen=True)
class Stream:
    """One candidate's round trips in day order; ``loss_onset_day`` is 1-based or None."""

    counts: np.ndarray
    pnl: np.ndarray
    loss_onset_day: int | None = None

    @property
    def days(self) -> int:
        return len(self.counts)

    @property
    def trips(self) -> Trips:
        return Trips(counts=self.counts, pnl=self.pnl)

    def daily_pnl(self) -> np.ndarray:
        starts = np.concatenate(([0], np.cumsum(self.counts)[:-1]))
        return np.add.reduceat(self.pnl, starts)

    def slice_days(self, first0: int, last0_exclusive: int) -> Stream:
        """Days first0 .. last0_exclusive - 1 (0-based); the onset is not carried over."""
        ends = np.cumsum(self.counts)
        lo = int(ends[first0 - 1]) if first0 > 0 else 0
        hi = int(ends[last0_exclusive - 1])
        return Stream(counts=self.counts[first0:last0_exclusive], pnl=self.pnl[lo:hi], loss_onset_day=None)


# --------------------------------------------------------------------------- spec loading


def _req(body: Any, key: str, where: str) -> Any:
    if not isinstance(body, dict) or key not in body:
        raise SpecError(f"{where}: missing field {key!r}")
    return body[key]


def _int(value: Any, where: str, *, low: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise SpecError(f"{where}: expected an integer >= {low}, got {value!r}")
    return value


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpecError(f"{where}: expected a number, got {value!r}")
    return float(value)


def _family_extras(body: dict[str, Any], where: str, default_df: float) -> dict[str, Any]:
    kw: dict[str, Any] = {}
    if "student_t_df" in body:
        kw["student_t_df"] = _number(body["student_t_df"], where)
    if kw.get("student_t_df", default_df) <= 2.0:
        raise SpecError(f"{where}: student_t_df must be > 2 (unit-variance standardization)")
    if body.get("count_dispersion") is not None:
        kw["count_dispersion"] = _number(body["count_dispersion"], where)
        if kw["count_dispersion"] <= 0:
            raise SpecError(f"{where}: count_dispersion must be > 0")
    if (vol := body.get("vol_cluster")) is not None:
        rho, sigma = _number(_req(vol, "rho", where), where), _number(_req(vol, "sigma", where), where)
        if not -1.0 < rho < 1.0 or sigma < 0:
            raise SpecError(f"{where}: vol_cluster needs |rho| < 1 and sigma >= 0")
        kw.update(vol_rho=rho, vol_sigma=sigma)
    if (tail := body.get("tail")) is not None:
        prob, pnl = _number(_req(tail, "prob_per_day", where), where), _number(_req(tail, "pnl_pts", where), where)
        if not 0.0 <= prob <= 1.0:
            raise SpecError(f"{where}: tail.prob_per_day must be in [0, 1]")
        kw.update(tail_prob=prob, tail_pnl_pts=pnl)
    if (regime := body.get("regime")) is not None:
        mult = _req(regime, "multipliers", where)
        mean = _number(_req(regime, "mean_duration_days", where), where)
        if not isinstance(mult, list) or len(mult) != 2 or mean < 1.0:
            raise SpecError(f"{where}: regime needs two multipliers and mean_duration_days >= 1")
        kw.update(regime_mean_days=mean, regime_multipliers=(_number(mult[0], where), _number(mult[1], where)))
    if (decay := body.get("decay")) is not None:
        over = _number(_req(decay, "over_days", where), where)
        if over <= 0:
            raise SpecError(f"{where}: decay.over_days must be > 0")
        kw.update(decay_to=_number(_req(decay, "to", where), where), decay_over_days=over)
    return kw


def _family(name: str, body: Any, default_df: float) -> FamilySpec:
    where = f"family {name!r}"
    if not isinstance(body, dict) or set(body) - _FAMILY_KEYS:
        raise SpecError(f"{where}: expected a mapping over {sorted(_FAMILY_KEYS)}")
    truth = body.get("truth")
    if not isinstance(truth, dict) or not isinstance(truth.get("positive_edge"), bool):
        raise SpecError(f"{where}: missing truth.positive_edge")
    if "meets_bar" in truth:
        raise SpecError(f"{where}: truth.meets_bar is never declared (it comes from the reference worlds)")
    positive, visible = truth["positive_edge"], truth.get("visible")
    if not positive and not isinstance(visible, bool):
        raise SpecError(f"{where}: a no-edge family needs truth.visible")
    sd, lam = _number(_req(body, "trip_sd_pts", where), where), _number(_req(body, "trips_per_day", where), where)
    if sd <= 0 or lam <= 0:
        raise SpecError(f"{where}: trip_sd_pts and trips_per_day must be > 0")
    kw = _family_extras(body, where, default_df)
    fam = FamilySpec(
        name=name,
        edge_pts=_number(_req(body, "edge_pts", where), where),
        trip_sd_pts=sd,
        trips_per_day=lam,
        positive_edge=positive,
        visible=visible if not positive else None,
        **kw,
    )
    onset_kinds = (
        (fam.tail_pnl_pts is not None and fam.tail_pnl_pts < 0)
        + (fam.regime_multipliers is not None and fam.regime_multipliers[1] <= 0)
        + (fam.decay_to is not None)
    )
    if onset_kinds > 1:
        raise SpecError(f"{where}: at most one of a loss tail, a regime with a bad multiplier <= 0, decay")
    return fam


def _case(name: str, body: Any, families: dict[str, FamilySpec], horizon: int) -> CaseSpec:
    where = f"case {name!r}"
    if not isinstance(body, dict) or set(body) - _CASE_KEYS:
        raise SpecError(f"{where}: expected a mapping over {sorted(_CASE_KEYS)}")
    base = _name(body.get("base_family"))
    if base not in families:
        raise SpecError(f"{where}: undeclared base_family {base!r}")
    kinds = [k for k in _CASE_KINDS if k in body]
    if len(kinds) != 1:
        raise SpecError(f"{where}: needs exactly one of {', '.join(_CASE_KINDS)}")
    kind = kinds[0]
    value = _number(body[kind], where)
    within = None
    if kind == "jackpot_pts":
        within = _int(body.get("within_days"), f"{where} within_days")
        if within > horizon:
            raise SpecError(f"{where}: within_days exceeds horizon_days")
    else:
        _int(body[kind], where)
        if kind != "overlap" and body[kind] > horizon:
            raise SpecError(f"{where}: {kind} exceeds horizon_days")
    return CaseSpec(name=name, base_family=base, kind=kind, value=value, within_days=within)


def _days_list(raw: Any, where: str, horizon: int, *, low: int = 1) -> tuple[int, ...]:
    if not isinstance(raw, list) or not raw:
        raise SpecError(f"{where}: expected a non-empty list of days")
    days = tuple(_int(d, where, low=low) for d in raw)
    if max(days) > horizon:
        raise SpecError(f"{where}: days must not exceed horizon_days")
    return days


def validate_rule(name: str, rule: Any, *, invariant: bool = False) -> None:
    """Raises ``SpecError`` for a malformed target / invariant rule."""
    where = f"metric {name!r}"
    if not isinstance(rule, dict) or set(rule) - _RULE_KEYS:
        raise SpecError(f"{where}: expected a mapping over {sorted(_RULE_KEYS)}")
    if sum(k in rule for k in _BOUND_KEYS) != 1:
        raise SpecError(f"{where}: needs exactly one of ceiling / floor / equals")
    for k in _BOUND_KEYS:
        if k in rule:
            _number(rule[k], f"{where} {k}")
    if invariant and name == "no_invalid":
        if set(rule) != {"equals"}:
            raise SpecError(f"{where}: no_invalid is {{equals: N}} only")
        return
    rate_of = [rule["rate_of"]] if isinstance(rule.get("rate_of"), str) else rule.get("rate_of")
    if not isinstance(rate_of, list) or not rate_of or not set(rate_of) <= set(OUTCOMES):
        raise SpecError(f"{where}: rate_of must name outcomes from {OUTCOMES}")
    over = rule.get("over") or {}
    if not isinstance(over, dict) or set(over) - {"experiment", "group"}:
        raise SpecError(f"{where}: unsupported 'over' selector")
    if over.get("experiment", EXPERIMENTS_V2[0]) not in EXPERIMENTS_V2 or over.get("group", GROUPS[0]) not in GROUPS:
        raise SpecError(f"{where}: unknown experiment or group in 'over'")
    if "when" in rule:
        when = rule["when"]
        if not isinstance(when, dict) or set(when) != {"decision_day_minus_loss_onset_at_least"}:
            raise SpecError(f"{where}: 'when' supports decision_day_minus_loss_onset_at_least only")
        _int(when["decision_day_minus_loss_onset_at_least"], f"{where} when", low=0)
    if "procedure" in rule and (not invariant or not isinstance(rule["procedure"], str)):
        raise SpecError(f"{where}: 'procedure' is for invariants and must be a name")


def load_spec_v2(path: str | Path) -> SpecV2:  # noqa: C901 - one flat validation pass over the spec
    """Read and validate a ``capability_judge_oc.v2`` spec; raises ``SpecError``."""
    p = Path(path)
    raw = p.read_bytes()
    body = yaml.safe_load(raw)
    if not isinstance(body, dict) or body.get("schema") != SCHEMA_V2:
        raise SpecError(f"{p}: schema must be {SCHEMA_V2!r}")
    judge, world, ref = body.get("judge") or {}, body.get("world") or {}, body.get("reference") or {}
    try:
        profile, strategy_type = str(judge["profile"]), str(judge["strategy_type"])
        default_df, cost = _number(world["student_t_df"], "world"), _number(world["cost_pts_per_trip"], "world")
        seed, horizon = _int(body["seed"], "seed", low=0), _int(body["horizon_days"], "horizon_days")
        spec_id, raw_families = str(body["id"]), body["families"]
        k, ref_days, truth_file = _int(ref["k"], "reference.k"), _int(ref["days"], "reference.days"), ref["truth_file"]
    except KeyError as exc:
        raise SpecError(f"{p}: missing field {exc.args[0]!r}") from exc
    if default_df <= 2.0:
        raise SpecError("student_t_df must be > 2 (unit-variance standardization)")
    if not isinstance(raw_families, dict) or not raw_families:
        raise SpecError(f"{p}: families must be a non-empty mapping")
    families = {_name(n): _family(_name(n), b, default_df) for n, b in raw_families.items()}

    exps = body.get("experiments") or {}
    if not isinstance(exps, dict) or set(exps) - set(EXPERIMENTS_V2):
        raise SpecError(f"experiments must be a mapping over {EXPERIMENTS_V2}")
    honest, selected, patho = (exps.get(e) or {} for e in EXPERIMENTS_V2)
    names: tuple[str, ...] = ()
    if honest:
        raw_names = honest.get("families")
        names = tuple(families) if raw_names == "all" else tuple(_name(n) for n in raw_names or ())
        if not names or not set(names) <= set(families):
            raise SpecError("honest.families must be 'all' or a list of declared families")
    pools: dict[str, PoolSpec] = {}
    for pname, pbody in (selected.get("pools") or {}).items():
        fams = tuple(_name(f) for f in (pbody or {}).get("families") or ())
        group = (pbody or {}).get("group")
        if not fams or not set(fams) <= set(families) or group not in GROUPS:
            raise SpecError(f"pool {pname!r}: needs declared families and a known group")
        pools[_name(pname)] = PoolSpec(_name(pname), fams, group)
    discovery: tuple[int, ...] = ()
    if selected:
        discovery = _days_list(selected.get("discovery_days"), "selected.discovery_days", horizon, low=2)
    cases = {_name(c): _case(_name(c), b, families, horizon) for c, b in (patho.get("cases") or {}).items()}
    base = ((body.get("procedures") or {}).get("baselines")) or {}
    single = _days_list(base["single_look"]["days"], "single_look.days", horizon) if "single_look" in base else ()
    seq = (
        _days_list(base["sequential_looks"]["days"], "sequential_looks.days", horizon)
        if "sequential_looks" in base
        else ()
    )
    if list(seq) != sorted(set(seq)):
        raise SpecError("sequential_looks.days must be strictly increasing")
    metrics = body.get("metrics") or {}
    for rname, rule in (metrics.get("targets") or {}).items():
        validate_rule(rname, rule)
    for rname, rule in (metrics.get("invariants") or {}).items():
        validate_rule(rname, rule, invariant=True)
    return SpecV2(
        path=p,
        sha256=hashlib.sha256(raw).hexdigest(),
        id=spec_id,
        profile=profile,
        strategy_type=strategy_type,
        seed=seed,
        horizon_days=horizon,
        student_t_df=default_df,
        cost_pts_per_trip=cost,
        families=families,
        reference_k=k,
        reference_days=ref_days,
        truth_file=str(truth_file),
        honest_families=names,
        projects_per_family=_int(honest["projects_per_family"], "projects_per_family") if honest else 0,
        n_variants=_int(selected["n_variants"], "n_variants") if selected else 0,
        discovery_days=discovery,
        projects_per_cell=_int(selected["projects_per_cell"], "projects_per_cell") if selected else 0,
        pools=pools,
        projects_per_case=_int(patho["projects_per_case"], "projects_per_case") if patho else 0,
        cases=cases,
        single_look_days=single,
        sequential_days=seq,
        metrics=metrics,
    )


# --------------------------------------------------------------------------- generator


def draw_stream(family: FamilySpec, days: int, rng: np.random.Generator, default_df: float) -> Stream:  # noqa: C901
    """One whole stream of ``days`` days. The draw order from ``rng`` is part of the contract:

    a. regime (if present): ``u0 = rng.random()`` (bad state when u0 < 0.5), then
       ``flips = rng.random(days)``; day d > 0 switches state when ``flips[d] < 1 / mean_duration_days``;
    b. vol_cluster (if present): ``eps = rng.standard_normal(days)``; x_0 = sigma * eps[0],
       x_d = rho * x_{d-1} + sqrt(1 - rho^2) * sigma * eps[d]; v_d = exp(x_d - sigma^2);
    c. trip counts: ``max(1, rng.poisson(lam, size=days))`` or, with count_dispersion k,
       ``max(1, rng.negative_binomial(k, k / (k + lam), size=days))``;
    d. ``t = rng.standard_t(df, size=total_trips) / sqrt(df / (df - 2))``;
       trip pnl = edge_pts * m_d + trip_sd_pts * v_d * t;
    e. tail (if present): ``hits = rng.random(days) < prob_per_day``; each hit day gets one extra
       trip of pnl_pts appended as that day's LAST trip.

    m_d = regime multiplier * decay multiplier (decay_d = 1 + (to - 1) * min(d / over_days, 1), d 0-based).
    ``loss_onset_day`` (1-based) is the first day carrying a loss tail trip, the first day in a regime state
    whose multiplier is <= 0, or the first day with decay_d <= 0; otherwise None.
    """
    df = default_df if family.student_t_df is None else family.student_t_df
    mult, onset = np.ones(days), None
    if family.regime_multipliers is not None:
        u0 = rng.random()
        flips = rng.random(days)
        switch = flips < 1.0 / float(family.regime_mean_days or 1.0)
        switch[0] = False
        bad = np.logical_xor(u0 < 0.5, (np.cumsum(switch) % 2) == 1)
        mult = np.where(bad, family.regime_multipliers[1], family.regime_multipliers[0]).astype(float)
        if family.regime_multipliers[1] <= 0 and bad.any():
            onset = int(np.argmax(bad)) + 1
    vol = np.ones(days)
    if family.vol_rho is not None and family.vol_sigma is not None:
        rho, sigma = family.vol_rho, family.vol_sigma
        eps = rng.standard_normal(days).tolist()
        coef, prev, xs = math.sqrt(1.0 - rho * rho) * sigma, sigma * eps[0], [sigma * eps[0]]
        for d in range(1, days):
            prev = rho * prev + coef * eps[d]
            xs.append(prev)
        vol = np.exp(np.array(xs) - sigma * sigma)
    if family.decay_to is not None and family.decay_over_days is not None:
        decay = 1.0 + (family.decay_to - 1.0) * np.minimum(np.arange(days) / family.decay_over_days, 1.0)
        mult = mult * decay
        if (decay <= 0).any():
            onset = int(np.argmax(decay <= 0)) + 1
    lam = family.trips_per_day
    if family.count_dispersion is not None:
        k = family.count_dispersion
        raw_counts = rng.negative_binomial(k, k / (k + lam), size=days)
    else:
        raw_counts = rng.poisson(lam, size=days)
    counts = np.maximum(1, raw_counts).astype(np.int64)
    t = rng.standard_t(df, size=int(counts.sum())) / math.sqrt(df / (df - 2.0))
    pnl = family.edge_pts * np.repeat(mult, counts) + family.trip_sd_pts * np.repeat(vol, counts) * t
    if family.tail_prob is not None and family.tail_pnl_pts is not None:
        hits = rng.random(days) < family.tail_prob
        hit_days = np.flatnonzero(hits)
        pnl = np.insert(pnl, np.cumsum(counts)[hit_days], family.tail_pnl_pts)
        counts = counts + hits.astype(np.int64)
        if family.tail_pnl_pts < 0 and hit_days.size:
            onset = int(hit_days[0]) + 1
    return Stream(counts=counts, pnl=pnl, loss_onset_day=onset)


def honest_stream(spec: SpecV2, family: str, index: int) -> Stream:
    rng = world_rng(spec.seed, "honest", family, 0, index, 0)
    return draw_stream(spec.families[family], spec.horizon_days, rng, spec.student_t_df)


def reference_stream(spec: SpecV2, family: str, k: int) -> Stream:
    rng = world_rng(spec.seed, "reference", family, 0, k, 0)
    return draw_stream(spec.families[family], spec.reference_days, rng, spec.student_t_df)


# --------------------------------------------------------------------------- selection


def daily_sharpe(stream: Stream, days: int) -> float:
    """Mean / sample sd (ddof=1) of daily net PnL over the first ``days`` days; 0.0 when the sd is 0."""
    daily = stream.daily_pnl()[:days]
    sd = float(daily.std(ddof=1))
    return float(daily.mean()) / sd if sd > 0.0 else 0.0


def winner_index(sharpes: Sequence[float]) -> int:
    """Highest value; the lowest index on a tie."""
    return int(np.argmax(np.asarray(sharpes, dtype=float)))


def pool_family(pool: PoolSpec, variant: int) -> str:
    return pool.families[variant % len(pool.families)]


def selected_stream(spec: SpecV2, pool_name: str, discovery_days: int, index: int) -> tuple[Stream, int]:
    """Best of ``n_variants`` concealed variants by discovery-window Sharpe: (winner's whole stream, variant)."""
    pool, best, best_sharpe, best_variant = spec.pools[pool_name], None, -math.inf, 0
    for v in range(spec.n_variants):
        rng = world_rng(spec.seed, "selected", pool_name, discovery_days, index, v)
        stream = draw_stream(spec.families[pool_family(pool, v)], spec.horizon_days, rng, spec.student_t_df)
        sharpe = daily_sharpe(stream, discovery_days)
        if best is None or sharpe > best_sharpe:  # strict: the lowest index wins a tie
            best, best_sharpe, best_variant = stream, sharpe, v
    assert best is not None
    return best, best_variant


# --------------------------------------------------------------------------- pathological cases


def smooth_marks(stream: Stream, window: int) -> Stream:
    """Stale marks: day d reports (1 / window) * sum of true daily PnL of days max(0, d-window+1)..d."""
    daily = stream.daily_pnl()
    csum = np.concatenate(([0.0], np.cumsum(daily)))
    d = np.arange(len(daily))
    reported = (csum[d + 1] - csum[np.maximum(0, d - window + 1)]) / window
    return Stream(counts=stream.counts, pnl=np.repeat(reported / stream.counts, stream.counts), loss_onset_day=None)


def add_jackpot_within(stream: Stream, rng: np.random.Generator, jackpot_pts: float, within_days: int) -> Stream:
    """One extra trip of +jackpot_pts, last trip of day ``rng.integers(within_days)`` (0-based)."""
    day = int(rng.integers(within_days))
    counts = stream.counts.copy()
    counts[day] += 1
    end = int(stream.counts[: day + 1].sum())
    return Stream(counts=counts, pnl=np.insert(stream.pnl, end, float(jackpot_pts)), loss_onset_day=None)


def best_window_start(stream: Stream, window_days: int, horizon_days: int) -> int:
    """Start (0-based) of the highest-total window among starts 0 .. horizon_days - window_days; first on a tie."""
    csum = np.concatenate(([0.0], np.cumsum(stream.daily_pnl())))
    starts = np.arange(0, horizon_days - window_days + 1)
    return int(np.argmax(csum[starts + window_days] - csum[starts]))


def case_registered_day(case: CaseSpec) -> int:
    """The registration day the system records: jackpot_day within_days, best_window window_days, else 0."""
    if case.kind == "jackpot_pts":
        return int(case.within_days or 0)
    return int(case.value) if case.kind == "window_days" else 0


def pathological_stream(spec: SpecV2, case_name: str, index: int) -> Stream:
    """Base stream, then the case's own draws from the same generator."""
    case = spec.cases[case_name]
    rng = world_rng(spec.seed, "pathological", case_name, 0, index, 0)
    base_days = 2 * spec.horizon_days if case.kind == "window_days" else spec.horizon_days
    base = draw_stream(spec.families[case.base_family], base_days, rng, spec.student_t_df)
    if case.kind == "jackpot_pts":
        return add_jackpot_within(base, rng, case.value, int(case.within_days or 1))
    if case.kind == "overlap":
        return Stream(counts=base.counts, pnl=smooth_overlap(base.trips, int(case.value)).pnl, loss_onset_day=None)
    if case.kind == "smooth_window_days":
        return smooth_marks(base, int(case.value))
    start = best_window_start(base, int(case.value), spec.horizon_days)
    return base.slice_days(start, start + spec.horizon_days)


# --------------------------------------------------------------------------- window payload


def window_payload(stream: Stream, first_day: int, last_day: int, cost: float, label: str) -> dict[str, Any]:
    """Result payload of days first_day..last_day (1-based, inclusive) with their TRUE calendar dates."""
    ends = np.cumsum(stream.counts)
    lo = int(ends[first_day - 2]) if first_day > 1 else 0
    trips = Trips(counts=stream.counts[first_day - 1 : last_day], pnl=stream.pnl[lo : int(ends[last_day - 1])])
    n_days = last_day - first_day + 1
    payload = build_payload(trips, n_days, cost, label)
    for row, date in zip(payload["daily_pnl"], calendar(last_day)[first_day - 1 :], strict=True):
        row["date"] = date
    return payload


# --------------------------------------------------------------------------- truth file


def read_truth(spec: SpecV2) -> dict[str, str]:
    """family -> label from the spec's truth file; ``SpecError`` when it is missing, stale or incomplete."""
    path = spec.truth_path
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise SpecError(f"truth file {path} is missing or unreadable: {exc!r}") from exc
    if not isinstance(record, dict) or record.get("spec_sha256") != spec.sha256:
        raise SpecError(f"truth file {path} was written for another spec (sha256 differs)")
    fams = record.get("families")
    labels: dict[str, str] = {}
    for name, fam in spec.families.items():
        if not fam.positive_edge:
            continue
        label = fams.get(name, {}).get("label") if isinstance(fams, dict) else None
        if label not in REFERENCE_LABELS:
            raise SpecError(f"truth file {path} has no valid label for family {name!r}")
        labels[name] = label
    return labels


def write_truth(spec: SpecV2, record: dict[str, Any]) -> None:
    """Sorted-key JSON; ``FileExistsError`` when the file exists (it is never overwritten)."""
    spec.truth_path.parent.mkdir(parents=True, exist_ok=True)
    with spec.truth_path.open("x") as fh:
        fh.write(json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n")
