"""Judge operating-characteristic benchmark: run spec ``judge_oc_v1`` (see its header).

Generates synthetic maker backtest results with a known edge, hands each to the
strict Gate C judge (``vm_ul6_strict_v2`` blocking sub-gates + ``derive_verdict``)
and writes a deterministic summary of verdict rates.

    python -m research capability judge-oc --spec <yaml> --out <dir> [--workers N] [--scale F]

Output directory: ``summary.json`` (deterministic: no clock, no host), ``worlds.csv``,
``run_info.json`` (commit, versions, wall time) and ``manifest.json`` (sha256 of the
other three, written last). Exit 0 ok, 2 refused/bad spec, 3 an INVALID verdict
occurred (the harness fed the judge a malformed result; outputs say ``usable: false``).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import math
import platform
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import structlog

from hft_platform.alpha._gate_c import _invoke_sub_gates_with_verdict
from hft_platform.alpha._validation_profile import load_profile
from hft_platform.alpha.outcomes import VERDICT_RULES_VERSION, Verdict
from research.registry.capability_worlds import (
    ClassSpec,
    Spec,
    SpecError,
    Trips,
    add_jackpot,
    build_payload,
    draw_trips,
    load_spec,
    smooth_overlap,
    world_rng,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_WORKERS = 8
WORLDS_PER_TASK = 50
E2_PROJECTS_PER_TASK = 5
SCALED_REFERENCE_CAP = 2000
WILSON_Z = 1.959963984540054
VERDICTS = tuple(v.value for v in Verdict)
CSV_COLUMNS = (
    "experiment",
    "class_or_case",
    "days",
    "index",
    "n_variants",
    "verdict",
    "failing",
    "total_pnl_pts",
    "n_trips",
)
LIMITATIONS = (
    "worlds are generated at the round-trip level, after any simulator: no engine, data, cost or fill effects",
    "the taker lane is not measured (its sample counts and Sharpe checks live in run_gate_c)",
    "look-ahead or data defects are indistinguishable from a real edge at the result level",
)
_OVER_KEYS = {"experiment", "truth", "days", "n_variants"}
_TRUTH_KEYS = {"positive_edge", "meets_bar"}

_STATE: dict[str, Any] = {}


def wilson_interval(k: int, n: int, z: float = WILSON_Z) -> tuple[float, float]:
    """Wilson score interval for k successes in n trials; (0, 1) when n == 0."""
    if n <= 0:
        return 0.0, 1.0
    p, z2 = k / n, z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z2 / (4.0 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def _scaled(n: int, scale: float) -> int:
    return max(1, round(int(n) * scale))


def _profile_path(spec: Spec) -> Path:
    p = Path(spec.profile)
    return p if p.is_absolute() else REPO_ROOT / p


def _init_worker(spec_path: str, spec_sha: str, silence_logs: bool) -> None:
    """Load the spec in one pool worker.

    ``silence_logs`` mutes the per-call structlog noise, in worker processes only.
    """
    if silence_logs:
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    spec = load_spec(spec_path)
    if spec.sha256 != spec_sha:
        raise RuntimeError("spec changed on disk between parent and worker")
    profile = load_profile(_profile_path(spec))
    _STATE.update(spec=spec, profile=profile, thresholds=profile.thresholds_for(strategy_type=spec.strategy_type))


def _judge(payload: dict[str, Any]) -> tuple[str, list[str], str]:
    """(verdict, failing blocking gates, detail text when INVALID)."""
    advisory, _, verdict = _invoke_sub_gates_with_verdict(
        strategy_type=_STATE["spec"].strategy_type,
        result_payload=payload,
        thresholds=_STATE["thresholds"],
        profile=_STATE["profile"],
    )
    failing = list(verdict.failing)
    detail = ""
    if verdict.verdict is Verdict.INVALID:
        detail = "; ".join(f"{e['name']}: {e['details']}" for e in advisory if e["name"] in failing)
    return verdict.verdict.value, failing, detail


def _row(experiment: str, name: str, days: int, index: int, n_variants: int | None, trips: Trips) -> dict[str, Any]:
    payload = build_payload(trips, days, _STATE["spec"].cost_pts_per_trip, f"{experiment}:{name}")
    verdict, failing, detail = _judge(payload)
    return {
        "experiment": experiment,
        "class_or_case": name,
        "days": days,
        "index": index,
        "n_variants": n_variants,
        "verdict": verdict,
        "failing": failing,
        "total_pnl_pts": payload["pnl_pts"],
        "n_trips": len(payload["trade_pnl"]),
        "detail": detail,
    }


def class_trips(spec: Spec, experiment: str, cls: ClassSpec, days: int, index: int, variant: int = 0) -> Trips:
    return draw_trips(cls, days, world_rng(spec.seed, experiment, cls.name, days, index, variant), spec.student_t_df)


def case_trips(spec: Spec, case: str, days: int, index: int) -> Trips:
    body = spec.experiments["pathological_null"]["cases"][case]
    rng = world_rng(spec.seed, "pathological_null", case, days, index)
    trips = draw_trips(spec.classes[body["base_class"]], days, rng, spec.student_t_df)
    if "jackpot_pts" in body:
        return add_jackpot(trips, rng, float(body["jackpot_pts"]))
    return smooth_overlap(trips, int(body["overlap"]))


def variant_totals(spec: Spec, cls: ClassSpec, days: int, project: int, n_variants: int) -> np.ndarray:
    """Total net PnL of variants 0..n-1 of one project (no payloads built)."""
    return np.array(
        [class_trips(spec, "selection_on_null", cls, days, project, v).pnl.sum() for v in range(n_variants)]
    )


def select_winner(totals: np.ndarray, n_variants: int) -> int:
    """Highest total among the first n variants (lowest index on a tie)."""
    return int(np.argmax(totals[:n_variants]))


def _run_task(task: tuple[Any, ...]) -> list[dict[str, Any]]:
    """The rows of one task.

    Its first item names the kind (``ref``, ``e1``, ``e3``); any other kind is an ``e2`` task.
    """
    spec: Spec = _STATE["spec"]
    kind = task[0]
    if kind == "ref":
        _, name, days = task
        return [_row("reference", name, days, 0, None, class_trips(spec, "reference", spec.classes[name], days, 0))]
    if kind == "e1":
        _, name, days, i0, i1 = task
        return [
            _row(
                "single_submission",
                name,
                days,
                i,
                None,
                class_trips(spec, "single_submission", spec.classes[name], days, i),
            )
            for i in range(i0, i1)
        ]
    if kind == "e3":
        _, case, days, i0, i1 = task
        return [_row("pathological_null", case, days, i, None, case_trips(spec, case, days, i)) for i in range(i0, i1)]
    _, name, days, p0, p1, n_list = task
    cls, rows = spec.classes[name], []
    for project in range(p0, p1):
        totals = variant_totals(spec, cls, days, project, max(n_list))
        for n in n_list:
            winner = select_winner(totals, n)
            trips = class_trips(spec, "selection_on_null", cls, days, project, winner)
            rows.append(_row("selection_on_null", name, days, project, n, trips))
    return rows


def build_tasks(spec: Spec, scale: float) -> list[tuple[Any, ...]]:
    ref_days = spec.reference_days if scale >= 1.0 else min(spec.reference_days, SCALED_REFERENCE_CAP)
    tasks: list[tuple[Any, ...]] = [("ref", name, ref_days) for name in spec.classes]
    ex = spec.experiments

    def chunks(n: int, size: int) -> list[tuple[int, int]]:
        return [(i, min(n, i + size)) for i in range(0, n, size)]

    if "single_submission" in ex:
        e1 = ex["single_submission"]
        names = list(spec.classes) if e1["classes"] == "all" else list(e1["classes"])
        for name in names:
            for days in e1["days"]:
                tasks += [
                    ("e1", name, int(days), a, b)
                    for a, b in chunks(_scaled(e1["worlds_per_cell"], scale), WORLDS_PER_TASK)
                ]
    if "selection_on_null" in ex:
        e2 = ex["selection_on_null"]
        n_list = tuple(int(n) for n in e2["n_variants"])
        for name in e2["classes"]:
            for days in e2["days"]:
                tasks += [
                    ("e2", name, int(days), a, b, n_list)
                    for a, b in chunks(_scaled(e2["projects_per_cell"], scale), E2_PROJECTS_PER_TASK)
                ]
    if "pathological_null" in ex:
        e3 = ex["pathological_null"]
        for case in e3["cases"]:
            for days in e3["days"]:
                tasks += [
                    ("e3", case, int(days), a, b)
                    for a, b in chunks(_scaled(e3["worlds_per_cell"], scale), WORLDS_PER_TASK)
                ]
    return tasks


def _validate_rule(name: str, rule: dict[str, Any]) -> None:
    over = rule.get("over") or {}
    if set(over) - _OVER_KEYS or set(over.get("truth") or {}) - _TRUTH_KEYS:
        raise SpecError(f"metric {name!r}: unsupported 'over' selector")
    if "rate_of" not in rule or sum(k in rule for k in ("ceiling", "floor", "equals")) != 1:
        raise SpecError(f"metric {name!r}: needs rate_of and exactly one of ceiling / floor / equals")
    rate_of = [rule["rate_of"]] if isinstance(rule["rate_of"], str) else list(rule["rate_of"])
    if not set(rate_of) <= set(VERDICTS):
        raise SpecError(f"metric {name!r}: unknown verdict in rate_of")


def _selected(
    rows: list[dict[str, Any]], over: dict[str, Any], truth: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    def keep(r: dict[str, Any]) -> bool:
        return (
            ("experiment" not in over or r["experiment"] == over["experiment"])
            and ("days" not in over or r["days"] in over["days"])
            and ("n_variants" not in over or r["n_variants"] == over["n_variants"])
            and all(truth[r["class_or_case"]][k] == v for k, v in (over.get("truth") or {}).items())
        )

    return [r for r in rows if keep(r)]


def evaluate_rule(rule: dict[str, Any], rows: list[dict[str, Any]], truth: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Count, denominator, rate, Wilson 95% interval and met/not met for one target or invariant.

    A ceiling is met only when the interval's upper bound is <= ceiling, a floor only
    when its lower bound is >= floor, ``equals`` when the observed rate equals it.
    An empty selection is never met.
    """
    over = rule.get("over") or {}
    rate_of = [rule["rate_of"]] if isinstance(rule["rate_of"], str) else list(rule["rate_of"])
    selected = _selected(rows, over, truth)
    n, k = len(selected), sum(1 for r in selected if r["verdict"] in rate_of)
    lo, hi = wilson_interval(k, n)
    out: dict[str, Any] = {
        "over": over,
        "rate_of": rate_of,
        "count": k,
        "denominator": n,
        "rate": k / n if n else None,
        "wilson95": [lo, hi],
    }
    if "ceiling" in rule:
        out["ceiling"], out["met"] = rule["ceiling"], n > 0 and hi <= rule["ceiling"]
    elif "floor" in rule:
        out["floor"], out["met"] = rule["floor"], n > 0 and lo >= rule["floor"]
    else:
        out["equals"], out["met"] = rule["equals"], n > 0 and k / n == rule["equals"]
    return out


def class_truth(spec: Spec, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """meets_bar = judge verdict on the reference world is PASS; cases never have an edge."""
    ref = {r["class_or_case"]: r for r in rows if r["experiment"] == "reference"}
    truth: dict[str, dict[str, Any]] = {}
    for name, cls in spec.classes.items():
        r = ref[name]
        truth[name] = {
            "edge_pts": cls.edge_pts,
            "trip_sd_pts": cls.trip_sd_pts,
            "trips_per_day": cls.trips_per_day,
            "positive_edge": cls.positive_edge,
            "meets_bar": r["verdict"] == Verdict.PASS.value,
            "reference_days": r["days"],
            "reference_verdict": r["verdict"],
            "reference_failing": r["failing"],
        }
    for case in (spec.experiments.get("pathological_null") or {}).get("cases", {}):
        truth[case] = {"positive_edge": False, "meets_bar": False}
    return truth


def _cells(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault((r["experiment"], r["class_or_case"], r["days"], r["n_variants"] or 0), []).append(r)
    cells = []
    for (experiment, name, days, n_variants), members in sorted(groups.items()):
        verdicts, gates = Counter(r["verdict"] for r in members), Counter(g for r in members for g in r["failing"])
        cells.append(
            {
                "experiment": experiment,
                "class_or_case": name,
                "days": days,
                "n_variants": n_variants or None,
                "n_worlds": len(members),
                "verdicts": {v: verdicts.get(v, 0) for v in VERDICTS},
                "gate_failures": dict(sorted(gates.items())),
            }
        )
    return cells


def _kill_share(spec: Spec, rows: list[dict[str, Any]], truth: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Share of KILL for positive-edge classes that do not meet the bar (single_submission)."""

    def stat(members: list[dict[str, Any]]) -> dict[str, Any]:
        k = sum(1 for r in members if r["verdict"] == Verdict.KILL.value)
        lo, hi = wilson_interval(k, len(members))
        return {"count": k, "denominator": len(members), "rate": k / len(members), "wilson95": [lo, hi]}

    out: dict[str, Any] = {}
    for name, t in truth.items():
        if name not in spec.classes or not t["positive_edge"] or t["meets_bar"]:
            continue
        mine = [r for r in rows if r["experiment"] == "single_submission" and r["class_or_case"] == name]
        by_days: dict[int, list[dict[str, Any]]] = {}
        for r in mine:
            by_days.setdefault(r["days"], []).append(r)
        out[name] = {str(d): stat(m) for d, m in sorted(by_days.items())}
        out[name]["all_days"] = stat(mine)
    return out


def summarize(spec: Spec, rows: list[dict[str, Any]], *, scale: float, profile_sha: str) -> dict[str, Any]:
    truth = class_truth(spec, rows)
    metrics = spec.metrics
    invalid = [r for r in rows if r["verdict"] == Verdict.INVALID.value]
    warnings = [
        f"class {n!r} meets_bar without a positive edge (reference world PASSed)"
        for n, t in truth.items()
        if t["meets_bar"] and not t["positive_edge"]
    ]
    return {
        "spec_id": spec.id,
        "spec_sha256": spec.sha256,
        "profile": {"path": spec.profile, "sha256": profile_sha},
        "verdict_rules_version": VERDICT_RULES_VERSION,
        "seed": spec.seed,
        "scale": scale,
        "not_for_record": scale != 1.0,
        "usable": not invalid,
        "n_worlds_judged": len(rows),
        "n_invalid": len(invalid),
        "invalid_examples": [
            {k: r[k] for k in ("experiment", "class_or_case", "days", "index", "failing", "detail")}
            for r in sorted(invalid, key=_sort_key)[:5]
        ],
        "limitations": list(LIMITATIONS),
        "warnings": warnings,
        "truth": truth,
        "cells": _cells(rows),
        "sub_bar_kill_share": _kill_share(spec, rows, truth),
        "targets": {n: evaluate_rule(r, rows, truth) for n, r in (metrics.get("targets") or {}).items()},
        "invariants": {n: evaluate_rule(r, rows, truth) for n, r in (metrics.get("invariants") or {}).items()},
    }


def _sort_key(r: dict[str, Any]) -> tuple[Any, ...]:
    return (r["experiment"], r["class_or_case"], r["days"], r["n_variants"] or 0, r["index"])


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _check_out_dir(out: Path) -> str | None:
    """Why ``out`` is refused, or None: must be new or empty and outside every git checkout."""
    if out == REPO_ROOT or REPO_ROOT in out.parents or any((p / ".git").exists() for p in (out, *out.parents)):
        return f"--out {out} is inside a git worktree"
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        return f"--out {out} exists and is not an empty directory"
    return None


def _write_outputs(out: Path, summary: dict[str, Any], rows: list[dict[str, Any]], info: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + "\n")
    with (out / "worlds.csv").open("w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for r in sorted(rows, key=_sort_key):
            writer.writerow(
                [
                    r["experiment"],
                    r["class_or_case"],
                    r["days"],
                    r["index"],
                    "" if r["n_variants"] is None else r["n_variants"],
                    r["verdict"],
                    "|".join(r["failing"]),
                    repr(r["total_pnl_pts"]),
                    r["n_trips"],
                ]
            )
    (out / "run_info.json").write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")
    files = {name: _sha256_file(out / name) for name in ("summary.json", "worlds.csv", "run_info.json")}
    (out / "manifest.json").write_text(
        json.dumps({"algorithm": "sha256", "files": files}, indent=2, sort_keys=True) + "\n"
    )


def run_judge_oc(spec_path: Path, out_dir: Path, *, workers: int = 4, scale: float = 1.0) -> int:
    t0, started = time.monotonic(), datetime.now(UTC)
    out = out_dir.resolve()
    problem = _check_out_dir(out)
    if problem:
        sys.stderr.write(f"refused: {problem}\n")
        return 2
    try:
        spec = load_spec(spec_path)
        for name, rule in {**(spec.metrics.get("targets") or {}), **(spec.metrics.get("invariants") or {})}.items():
            _validate_rule(name, rule)
        profile_file = _profile_path(spec)
        profile_sha = _sha256_file(profile_file)
        tasks = build_tasks(spec, scale)
    except (SpecError, KeyError, OSError) as exc:
        sys.stderr.write(f"spec error: {exc!r}\n")
        return 2

    n_workers = max(1, min(int(workers), MAX_WORKERS))
    init_args = (str(spec_path), spec.sha256)
    if n_workers == 1:
        _init_worker(*init_args, False)
        chunks = [_run_task(t) for t in tasks]
    else:
        with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker, initargs=(*init_args, True)) as pool:
            chunks = list(pool.map(_run_task, tasks, chunksize=1))
    rows = [r for chunk in chunks for r in chunk]

    summary = summarize(spec, rows, scale=scale, profile_sha=profile_sha)
    info = {
        "started_at_utc": started.isoformat(),
        "wall_time_s": round(time.monotonic() - t0, 3),
        "workers": n_workers,
        "workers_requested": int(workers),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "python": platform.python_version(),
        "numpy": np.__version__,
        "platform": platform.platform(),
    }
    _write_outputs(out, summary, rows, info)
    tag = " NOT-FOR-RECORD (scaled)" if summary["not_for_record"] else ""
    print(
        f"judge-oc {spec.id}: worlds={len(rows)} invalid={summary['n_invalid']} usable={summary['usable']}"
        f" wall={info['wall_time_s']}s out={out}{tag}"
    )
    return 0 if summary["usable"] else 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m research capability")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("judge-oc", help="judge operating characteristic on synthetic worlds")
    p.add_argument("--spec", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path, help="new or empty directory outside the git worktree")
    p.add_argument("--workers", type=int, default=4, help=f"worker processes (default 4, cap {MAX_WORKERS})")
    p.add_argument(
        "--scale", type=float, default=1.0, help="multiply worlds/projects per cell (smoke runs; not for record)"
    )
    p2 = sub.add_parser("judge-oc-v2", help="judge operating characteristic on project streams and procedures (v2)")
    p2.add_argument("--spec", required=True, type=Path)
    p2.add_argument("--out", required=True, type=Path, help="new or empty directory outside the git worktree")
    p2.add_argument("--workers", type=int, default=4, help=f"worker processes (default 4, cap {MAX_WORKERS})")
    p2.add_argument("--scale", type=float, default=1.0, help="multiply projects per cell (smoke runs; not for record)")
    p2.add_argument("--procedures", default=None, help="comma-separated procedure names (default: the baselines)")
    p3 = sub.add_parser("judge-oc-v2-truth", help="write the v2 truth file from the reference worlds (once)")
    p3.add_argument("--spec", required=True, type=Path)
    p3.add_argument("--workers", type=int, default=4, help=f"worker processes (default 4, cap {MAX_WORKERS})")
    args = parser.parse_args(argv)
    if args.command in ("judge-oc-v2", "judge-oc-v2-truth"):
        from research.registry import capability_projects

        if args.command == "judge-oc-v2-truth":
            return capability_projects.run_truth_v2(args.spec, workers=args.workers)
        if args.scale <= 0:
            parser.error("--scale must be > 0")
        names = None if args.procedures is None else [n.strip() for n in args.procedures.split(",") if n.strip()]
        return capability_projects.run_judge_oc_v2(
            args.spec, args.out, workers=args.workers, scale=args.scale, procedures=names
        )
    if args.scale <= 0:
        parser.error("--scale must be > 0")
    return run_judge_oc(args.spec, args.out, workers=args.workers, scale=args.scale)


if __name__ == "__main__":
    raise SystemExit(main())
