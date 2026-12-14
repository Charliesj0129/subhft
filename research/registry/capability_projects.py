"""Judge benchmark on project streams: run spec ``judge_oc_v2`` (see its header).

    python -m research capability judge-oc-v2-truth --spec <yaml> [--workers N]
    python -m research capability judge-oc-v2 --spec <yaml> --out <dir> [--workers N] [--scale F] [--procedures a,b]

``judge-oc-v2-truth`` writes the spec's truth file once (labels of the positive-edge families from K reference
worlds). ``judge-oc-v2`` generates projects, lets each named procedure use the strict Gate C judge on them and
writes ``summary.json`` (deterministic: no clock, no host), ``projects.csv``, ``run_info.json`` and
``manifest.json`` (sha256 of the other three, written last). Exit 0 ok, 2 refused / bad spec, 3 an INVALID
verdict occurred (outputs say ``usable: false``; no truth file is written).
"""

from __future__ import annotations

import csv
import json
import logging
import platform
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
from hft_platform.alpha.outcomes import VERDICT_RULES_VERSION
from research.registry import capability_procedures as procs
from research.registry.capability_judge_oc import (
    MAX_WORKERS,
    REPO_ROOT,
    _check_out_dir,
    _git,
    _scaled,
    _sha256_file,
    wilson_interval,
)
from research.registry.capability_streams import (
    OUTCOMES,
    SpecV2,
    case_registered_day,
    honest_stream,
    load_spec_v2,
    pathological_stream,
    read_truth,
    reference_stream,
    selected_stream,
    window_payload,
    write_truth,
)
from research.registry.capability_worlds import SpecError

HONEST_CHUNK, SELECTED_CHUNK, PATHOLOGICAL_CHUNK = 20, 2, 20
CSV_COLUMNS = (
    "experiment",
    "name",
    "group",
    "discovery_days",
    "index",
    "procedure",
    "outcome",
    "decision_day",
    "n_calls",
    "loss_onset_day",
    "registered_day",
    "failing",
)
# The spec header's "What it does not measure" bullets.
LIMITATIONS_V2 = (
    "the backtest engines, the data pipeline, costs or fills: worlds are generated at the round-trip level, "
    "after any simulator",
    "the taker lane, and Gate C core checks (run_gate_c)",
    "look-ahead or data defects: at the result level a leak is indistinguishable from a real edge",
    "selection with the judge in the loop, correlated variants, and trial counts known to the system "
    "(every selection here is concealed)",
)
_STATE: dict[str, Any] = {}


# --------------------------------------------------------------------------- worker side


def _profile_file(spec: SpecV2) -> Path:
    p = Path(spec.profile)
    return p if p.is_absolute() else REPO_ROOT / p


def _init_worker(spec_path: str, spec_sha: str, silence_logs: bool, names: tuple[str, ...]) -> None:
    if silence_logs:  # per-call structlog noise; worker processes only
        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    spec = load_spec_v2(spec_path)
    if spec.sha256 != spec_sha:
        raise RuntimeError("spec changed on disk between parent and worker")
    profile = load_profile(_profile_file(spec))
    _STATE.update(
        spec=spec,
        profile=profile,
        thresholds=profile.thresholds_for(strategy_type=spec.strategy_type),
        procedures=procs.resolve_procedures(spec, names),
    )


def _judge_payload(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str, tuple[str, ...]]:
    advisory, _, verdict = _invoke_sub_gates_with_verdict(
        strategy_type=_STATE["spec"].strategy_type,
        result_payload=payload,
        thresholds=_STATE["thresholds"],
        profile=_STATE["profile"],
    )
    return advisory, verdict.verdict.value, tuple(verdict.failing)


def _score_project(
    experiment: str, name: str, discovery_days: int | None, index: int, stream: Any, registered_day: int, stats: dict
) -> list[dict[str, Any]]:
    spec: SpecV2 = _STATE["spec"]
    project = procs.Project(
        stream,
        spec.horizon_days,
        lambda payload: _judge_payload(payload),
        registered_day=registered_day,
        cost_pts_per_trip=spec.cost_pts_per_trip,
        label=f"{experiment}:{name}",
    )
    rows = []
    for pname, procedure in _STATE["procedures"].items():
        o = procs.run_procedure(pname, procedure, project)
        rows.append(
            {
                "experiment": experiment,
                "name": name,
                "discovery_days": discovery_days,
                "index": index,
                "procedure": pname,
                "outcome": o.outcome,
                "decision_day": o.decision_day,
                "n_calls": o.n_calls,
                "loss_onset_day": stream.loss_onset_day,
                "registered_day": registered_day,
                "failing": list(o.failing),
            }
        )
    invalid = [lk for lk in project.memo.values() if lk.verdict == "INVALID"]
    stats["n_projects"] += 1
    stats["n_calls"] += len(project.memo)
    stats["n_invalid"] += len(invalid)
    for lk in invalid[:2]:
        detail = "; ".join(f"{e['name']}: {e['details']}" for e in lk.entries if e["name"] in lk.failing)
        stats["invalid_examples"].append(
            {"experiment": experiment, "name": name, "index": index, "window": [lk.first_day, lk.last_day],
             "failing": list(lk.failing), "detail": detail}
        )  # fmt: skip
    return rows


def _run_task(task: tuple[Any, ...]) -> dict[str, Any]:
    spec: SpecV2 = _STATE["spec"]
    kind = task[0]
    if kind == "ref":
        _, family, k = task
        payload = window_payload(
            reference_stream(spec, family, k), 1, spec.reference_days, spec.cost_pts_per_trip, f"reference:{family}"
        )
        _, verdict, failing = _judge_payload(payload)
        return {"family": family, "k": k, "verdict": verdict, "failing": list(failing)}
    stats: dict[str, Any] = {"n_projects": 0, "n_calls": 0, "n_invalid": 0, "invalid_examples": []}
    rows: list[dict[str, Any]] = []
    if kind == "honest":
        _, family, i0, i1 = task
        for i in range(i0, i1):
            rows += _score_project("honest", family, None, i, honest_stream(spec, family, i), 0, stats)
    elif kind == "selected":
        _, pool, days, i0, i1 = task
        for i in range(i0, i1):
            rows += _score_project("selected", pool, days, i, selected_stream(spec, pool, days, i)[0], days, stats)
    else:
        _, case, i0, i1 = task
        reg = case_registered_day(spec.cases[case])
        for i in range(i0, i1):
            rows += _score_project("pathological", case, None, i, pathological_stream(spec, case, i), reg, stats)
    return {"rows": rows, **stats}


def build_tasks(spec: SpecV2, scale: float) -> list[tuple[Any, ...]]:
    def chunks(n: int, size: int) -> list[tuple[int, int]]:
        return [(i, min(n, i + size)) for i in range(0, n, size)]

    tasks: list[tuple[Any, ...]] = []
    for fam in spec.honest_families:
        tasks += [("honest", fam, a, b) for a, b in chunks(_scaled(spec.projects_per_family, scale), HONEST_CHUNK)]
    for pool in spec.pools:
        for days in spec.discovery_days:
            tasks += [
                ("selected", pool, days, a, b)
                for a, b in chunks(_scaled(spec.projects_per_cell, scale), SELECTED_CHUNK)
            ]
    for case in spec.cases:
        tasks += [
            ("pathological", case, a, b) for a, b in chunks(_scaled(spec.projects_per_case, scale), PATHOLOGICAL_CHUNK)
        ]
    return tasks


def _map_tasks(spec_path: Path, spec: SpecV2, tasks: list[tuple[Any, ...]], workers: int, names: tuple[str, ...]):
    n_workers = max(1, min(int(workers), MAX_WORKERS))
    init_args = (str(spec_path), spec.sha256)
    if n_workers == 1:
        _init_worker(*init_args, False, names)
        return n_workers, [_run_task(t) for t in tasks]
    with ProcessPoolExecutor(
        max_workers=n_workers, initializer=_init_worker, initargs=(*init_args, True, names)
    ) as pool:
        return n_workers, list(pool.map(_run_task, tasks, chunksize=1))


# --------------------------------------------------------------------------- groups and aggregation


def project_groups(spec: SpecV2, labels: dict[str, str]) -> dict[tuple[str, str], str]:
    """(experiment, family / pool / case) -> truth group."""
    out: dict[tuple[str, str], str] = {}
    for name in spec.honest_families:
        fam = spec.families[name]
        out[("honest", name)] = (
            labels[name] if fam.positive_edge else f"no_edge_{'visible' if fam.visible else 'hidden'}"
        )
    out.update({("selected", n): p.group for n, p in spec.pools.items()})
    out.update({("pathological", n): "pathological" for n in spec.cases})
    return out


def _rate_of(rule: dict[str, Any]) -> list[str]:
    return [rule["rate_of"]] if isinstance(rule["rate_of"], str) else list(rule["rate_of"])


def evaluate_rule(rule: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Count, denominator, rate, Wilson 95% interval and met / not met for one target or invariant.

    A ceiling is met only when the interval's upper bound is <= ceiling, a floor only when its lower bound is
    >= floor, ``equals`` when the observed rate equals it; an empty selection is never met. ``when`` narrows the
    count (not the denominator) to rows whose decision day lies at least N days after their loss onset.
    """
    over, rate_of = rule.get("over") or {}, _rate_of(rule)
    lag = (rule.get("when") or {}).get("decision_day_minus_loss_onset_at_least")
    selected = [
        r
        for r in rows
        if ("experiment" not in over or r["experiment"] == over["experiment"])
        and ("group" not in over or r["group"] == over["group"])
    ]

    def counted(r: dict[str, Any]) -> bool:
        if r["outcome"] not in rate_of:
            return False
        if lag is None:
            return True
        onset, day = r["loss_onset_day"], r["decision_day"]
        return onset is not None and day is not None and day - onset >= lag

    n, k = len(selected), sum(1 for r in selected if counted(r))
    lo, hi = wilson_interval(k, n)
    out: dict[str, Any] = {
        "over": over,
        "rate_of": rate_of,
        "count": k,
        "denominator": n,
        "rate": k / n if n else None,
        "wilson95": [lo, hi],
    }
    if lag is not None:
        out["when"] = rule["when"]
    if "ceiling" in rule:
        out["ceiling"], out["met"] = rule["ceiling"], n > 0 and hi <= rule["ceiling"]
    elif "floor" in rule:
        out["floor"], out["met"] = rule["floor"], n > 0 and lo >= rule["floor"]
    else:
        out["equals"], out["met"] = rule["equals"], n > 0 and k / n == rule["equals"]
    return out


def _outcome_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(r["outcome"] for r in rows)
    out: dict[str, Any] = {"n": len(rows)}
    for o in OUTCOMES:
        lo, hi = wilson_interval(counts[o], len(rows))
        out[o] = {"count": counts[o], "rate": counts[o] / len(rows) if rows else None, "wilson95": [lo, hi]}
    return out


def _cell_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    first = rows[0]
    out: dict[str, Any] = {
        "experiment": first["experiment"],
        "name": first["name"],
        "discovery_days": first["discovery_days"],
        "group": first["group"],
        **_outcome_stats(rows),
        "mean_n_calls": sum(r["n_calls"] for r in rows) / len(rows),
    }
    days = [r["decision_day"] for r in rows if r["outcome"] == "PASS"]
    keys = ("min", "q1", "median", "q3", "max")
    out["pass_decision_day"] = (
        dict(zip(keys, (float(q) for q in np.percentile(days, [0, 25, 50, 75, 100])), strict=True)) if days else None
    )
    if first["procedure"].startswith("single_look@"):
        out["failing_gates"] = dict(sorted(Counter(g for r in rows for g in r["failing"]).items()))
    return out


def _by(rows: list[dict[str, Any]], key: Any) -> dict[Any, list[dict[str, Any]]]:
    out: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(key(r), []).append(r)
    return dict(
        sorted(out.items(), key=lambda kv: tuple(str(x) for x in kv[0]) if isinstance(kv[0], tuple) else str(kv[0]))
    )


def summarize_procedure(
    spec: SpecV2,
    rows: list[dict[str, Any]],
    rows_by_procedure: dict[str, list[dict[str, Any]]],
    n_invalid: int,
    n_calls: int,
) -> dict[str, Any]:
    targets = {n: evaluate_rule(r, rows) for n, r in (spec.metrics.get("targets") or {}).items()}
    invariants: dict[str, Any] = {}
    for name, rule in (spec.metrics.get("invariants") or {}).items():
        if name == "no_invalid":
            invariants[name] = {
                "count": n_invalid,
                "denominator": n_calls,
                "equals": rule["equals"],
                "met": n_invalid == rule["equals"],
            }
        elif "procedure" in rule:
            other = rows_by_procedure.get(rule["procedure"])
            invariants[name] = (
                {"procedure": rule["procedure"], "met": None, "not_evaluated": True}
                if other is None
                else {"procedure": rule["procedure"], **evaluate_rule(rule, other)}
            )
        else:
            invariants[name] = evaluate_rule(rule, rows)
    return {
        "meets_dev_bar": all(t["met"] for t in targets.values())
        and all(i["met"] is not False for i in invariants.values()),
        "targets": targets,
        "invariants": invariants,
        "groups": {g: _outcome_stats(m) for g, m in _by(rows, lambda r: r["group"]).items()},
        "cells": [
            _cell_stats(m)
            for _, m in _by(rows, lambda r: (r["experiment"], r["name"], r["discovery_days"] or 0)).items()
        ],
    }


def summarize(
    spec: SpecV2,
    rows: list[dict[str, Any]],
    totals: dict[str, Any],
    groups: dict[tuple[str, str], str],
    *,
    names: list[str],
    scale: float,
    hashes: dict[str, str],
) -> dict[str, Any]:
    by_proc = {n: [r for r in rows if r["procedure"] == n] for n in names}
    n_invalid = totals["n_invalid"]
    return {
        "spec_id": spec.id,
        "spec_sha256": spec.sha256,
        "truth_file_sha256": hashes["truth"],
        "profile": {"path": spec.profile, "sha256": hashes["profile"]},
        "verdict_rules_version": VERDICT_RULES_VERSION,
        "procedures_module_sha256": hashes["procedures"],
        "procedures": names,
        "seed": spec.seed,
        "horizon_days": spec.horizon_days,
        "scale": scale,
        "not_for_record": scale != 1.0,
        "usable": n_invalid == 0,
        "n_projects": totals["n_projects"],
        "n_judge_calls": totals["n_calls"],
        "n_invalid": n_invalid,
        "invalid_examples": sorted(totals["invalid_examples"], key=lambda e: (e["experiment"], e["name"], e["index"]))[
            :5
        ],
        "limitations": list(LIMITATIONS_V2),
        "family_groups": {n: g for (e, n), g in groups.items() if e == "honest"},
        "pool_groups": {n: g for (e, n), g in groups.items() if e == "selected"},
        "case_groups": {n: g for (e, n), g in groups.items() if e == "pathological"},
        "by_procedure": {
            n: summarize_procedure(spec, by_proc[n], by_proc, n_invalid, totals["n_calls"]) for n in names
        },
    }


# --------------------------------------------------------------------------- output


def _sort_key(r: dict[str, Any]) -> tuple[Any, ...]:
    return (r["experiment"], r["name"], r["discovery_days"] or 0, r["index"], r["procedure"])


def _write_outputs(out: Path, summary: dict[str, Any], rows: list[dict[str, Any]], info: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + "\n")
    with (out / "projects.csv").open("w", newline="") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for r in sorted(rows, key=_sort_key):
            writer.writerow(
                ["|".join(v) if isinstance(v, list) else ("" if v is None else v) for v in (r[c] for c in CSV_COLUMNS)]
            )
    (out / "run_info.json").write_text(json.dumps(info, indent=2, sort_keys=True) + "\n")
    files = {n: _sha256_file(out / n) for n in ("summary.json", "projects.csv", "run_info.json")}
    (out / "manifest.json").write_text(
        json.dumps({"algorithm": "sha256", "files": files}, indent=2, sort_keys=True) + "\n"
    )


def _refuse(message: str) -> int:
    sys.stderr.write(f"{message}\n")
    return 2


def run_judge_oc_v2(
    spec_path: Path,
    out_dir: Path,
    *,
    workers: int = 4,
    scale: float = 1.0,
    procedures: list[str] | None = None,
) -> int:
    t0, started = time.monotonic(), datetime.now(UTC)
    out = out_dir.resolve()
    if problem := _check_out_dir(out):
        return _refuse(f"refused: {problem}")
    try:
        spec = load_spec_v2(spec_path)
        labels = read_truth(spec)
        names = tuple(procs.resolve_procedures(spec, procedures))
        hashes = {
            "truth": _sha256_file(spec.truth_path),
            "profile": _sha256_file(_profile_file(spec)),
            "procedures": _sha256_file(Path(procs.__file__)),
        }
        tasks = build_tasks(spec, scale)
    except (SpecError, KeyError, OSError) as exc:
        return _refuse(f"refused: {exc!r}")
    n_workers, results = _map_tasks(spec_path, spec, tasks, workers, names)
    rows = [r for res in results for r in res["rows"]]
    totals: dict[str, Any] = {k: sum(res[k] for res in results) for k in ("n_projects", "n_calls", "n_invalid")}
    totals["invalid_examples"] = [e for res in results for e in res["invalid_examples"]]
    groups = project_groups(spec, labels)
    for r in rows:
        r["group"] = groups[(r["experiment"], r["name"])]
    summary = summarize(spec, rows, totals, groups, names=list(names), scale=scale, hashes=hashes)
    info = {
        "started_at_utc": started.isoformat(),
        "wall_time_s": round(time.monotonic() - t0, 3),
        "workers": n_workers,
        "workers_requested": int(workers),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "python": platform.python_version(),
        "numpy": np.__version__,
    }
    _write_outputs(out, summary, rows, info)
    tag = " NOT-FOR-RECORD (scaled)" if summary["not_for_record"] else ""
    print(
        f"judge-oc-v2 {spec.id}: projects={totals['n_projects']} judge_calls={totals['n_calls']}"
        f" invalid={totals['n_invalid']} usable={summary['usable']} wall={info['wall_time_s']}s out={out}{tag}"
    )
    return 0 if summary["usable"] else 3


def run_truth_v2(spec_path: Path, *, workers: int = 4) -> int:
    """Judge ``reference.k`` reference worlds per positive-edge family and write the truth file (once)."""
    try:
        spec = load_spec_v2(spec_path)
        profile_sha = _sha256_file(_profile_file(spec))
    except (SpecError, KeyError, OSError) as exc:
        return _refuse(f"refused: {exc!r}")
    if spec.truth_path.exists():
        return _refuse(f"refused: truth file {spec.truth_path} already exists (it is written once)")
    fams = [n for n, f in spec.families.items() if f.positive_edge]
    tasks = [("ref", n, k) for n in fams for k in range(spec.reference_k)]
    _, results = _map_tasks(spec_path, spec, tasks, workers, ())
    n_invalid = sum(1 for r in results if r["verdict"] == "INVALID")
    if n_invalid:
        sys.stderr.write(f"{n_invalid} reference verdicts were INVALID; no truth file written\n")
        return 3
    families: dict[str, Any] = {}
    for name in fams:
        mine = [r for r in results if r["family"] == name]
        passes = sum(1 for r in mine if r["verdict"] == "PASS")
        label = "meets_bar" if passes == len(mine) else "sub_bar" if passes == 0 else "boundary"
        families[name] = {
            "label": label,
            "pass_count": passes,
            "verdict_counts": dict(sorted(Counter(r["verdict"] for r in mine).items())),
            "failing_gate_counts": dict(sorted(Counter(g for r in mine for g in r["failing"]).items())),
        }
    record = {
        "spec_id": spec.id,
        "spec_sha256": spec.sha256,
        "profile_sha256": profile_sha,
        "verdict_rules_version": VERDICT_RULES_VERSION,
        "judge_git_commit": _git("rev-parse", "HEAD"),
        "judge_git_dirty": bool(_git("status", "--porcelain")),
        "k": spec.reference_k,
        "days": spec.reference_days,
        "families": families,
    }
    try:
        write_truth(spec, record)
    except FileExistsError:
        return _refuse(f"refused: truth file {spec.truth_path} already exists (it is written once)")
    print(f"judge-oc-v2-truth {spec.id}: families={len(fams)} k={spec.reference_k} file={spec.truth_path}")
    return 0
