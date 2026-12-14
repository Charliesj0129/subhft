"""Judge operating-characteristic harness (spec judge_oc_v1): worlds, statistics, output contract.

None of these tests asserts what the judge's pass/kill rates are; those are the measurement.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pytest
import yaml

import research.registry.capability_judge_oc as oc
from hft_platform.alpha.outcomes import VERDICT_RULES_VERSION
from research.registry import capability_worlds as cw

REPO_ROOT = Path(__file__).resolve().parents[3]
SPEC_PATH = REPO_ROOT / "config/research/capability/judge_oc_v1.yaml"


@pytest.fixture(scope="module")
def spec() -> cw.Spec:
    return cw.load_spec(SPEC_PATH)


def _write_spec(tmp_path: Path, body: dict) -> Path:
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(body))
    return path


def _tiny_spec(tmp_path: Path) -> Path:
    """The real spec cut down to a handful of worlds (a few judge calls)."""
    body = yaml.safe_load(SPEC_PATH.read_text())
    body["reference_days"] = 60
    body["classes"] = {k: v for k, v in body["classes"].items() if k in ("null_wide", "above_bar_sr4")}
    body["experiments"] = {
        "single_submission": {"classes": "all", "days": [40, 60], "worlds_per_cell": 2},
        "selection_on_null": {"classes": ["null_wide"], "days": [60], "n_variants": [3, 100], "projects_per_cell": 2},
        "pathological_null": {**body["experiments"]["pathological_null"], "days": [60], "worlds_per_cell": 2},
    }
    return _write_spec(tmp_path, body)


def _argv(spec_path: Path, out: Path, *extra: str) -> list[str]:
    return ["judge-oc", "--spec", str(spec_path), "--out", str(out), *extra]


# ------------------------------------------------------------------ spec


def test_load_spec_reads_real_spec_and_keeps_null_class_name(spec):
    # YAML reads an unquoted `null:` key as None; the spec means the class named "null".
    assert spec.id == "judge_oc_v1" and spec.seed == 20261114
    assert "null" in spec.classes and None not in spec.classes
    assert spec.experiments["selection_on_null"]["classes"] == ["null", "null_wide"]
    assert len(spec.sha256) == 64


def test_load_spec_rejects_unknown_schema(tmp_path):
    body = yaml.safe_load(SPEC_PATH.read_text())
    body["schema"] = "capability_judge_oc.v2"
    with pytest.raises(cw.SpecError, match="schema"):
        cw.load_spec(_write_spec(tmp_path, body))


def test_load_spec_rejects_class_missing_edge_field(tmp_path):
    body = yaml.safe_load(SPEC_PATH.read_text())
    del body["classes"]["null_wide"]["edge_pts"]
    with pytest.raises(cw.SpecError, match="edge_pts"):
        cw.load_spec(_write_spec(tmp_path, body))


def test_trip_sd_solved_from_sharpe_matches_spec_formula(spec):
    cls = spec.classes["above_bar_sr4"]
    expected = math.sqrt(15.0**2 * (5 * 252 / 4.0**2 - 1))
    assert cls.trip_sd_pts == pytest.approx(expected)
    assert cw.solve_trip_sd(15.0, 4.0, 5) == pytest.approx(expected)
    # The compound-Poisson daily Sharpe implied by the solved sd returns the stated one.
    daily_sharpe = 5 * 15.0 / math.sqrt(5 * (cls.trip_sd_pts**2 + 15.0**2))
    assert daily_sharpe * math.sqrt(252) == pytest.approx(4.0)
    assert spec.classes["null"].trip_sd_pts == 40.0  # declared, not solved


# ------------------------------------------------------------------ worlds


def test_generated_world_obeys_accounting_identities(spec):
    cls, days = spec.classes["below_floor_sr4"], 30
    trips = oc.class_trips(spec, "single_submission", cls, days, 0)
    payload = cw.build_payload(trips, days, spec.cost_pts_per_trip, "t")
    rows, trade = payload["daily_pnl"], payload["trade_pnl"]
    assert len(rows) == days and payload["n_trading_days"] == days
    assert [r["date"] for r in rows[:3]] == ["2025-01-02", "2025-01-03", "2025-01-06"]  # Thu, Fri, Mon
    assert all(date.fromisoformat(r["date"]).weekday() < 5 for r in rows)
    assert len({r["date"] for r in rows}) == days
    start = 0
    for r in rows:
        day_trips = trade[start : start + r["trips"]]
        start += r["trips"]
        assert r["trips"] >= 1 and r["fills"] == 2 * r["trips"]
        assert r["pnl_pts"] == pytest.approx(sum(day_trips))
        assert r["gross_pts"] == pytest.approx(r["pnl_pts"] + spec.cost_pts_per_trip * r["trips"])
        assert r["wins"] == sum(1 for x in day_trips if x > 0)
        assert (r["final_pos"], r["residual_qty"], r["abs_residual_qty"], r["residual_mtm_pts"]) == (0, 0, 0, 0.0)
        assert r["mark_method"] == "settlement"
    assert start == len(trade)
    assert payload["n_fills"] == 2 * len(trade) == sum(r["fills"] for r in rows)
    assert payload["pnl_pts"] == pytest.approx(sum(trade))
    assert payload["pnl_per_fill"] == pytest.approx(payload["pnl_pts"] / payload["n_fills"])
    assert payload["fill_rate_per_day"] == pytest.approx(payload["n_fills"] / days)
    assert payload["adverse_fill_pct"] == 0.30 and payload["equity_curve"] is None
    assert "replay_parity_report" not in payload


def test_same_keys_give_identical_world_and_other_index_differs(spec):
    cls = spec.classes["null"]
    a = oc.class_trips(spec, "single_submission", cls, 40, 7)
    b = oc.class_trips(spec, "single_submission", cls, 40, 7)
    assert np.array_equal(a.pnl, b.pnl) and np.array_equal(a.counts, b.counts)
    assert not np.array_equal(a.pnl, oc.class_trips(spec, "single_submission", cls, 40, 8).pnl)
    assert not np.array_equal(a.pnl, oc.class_trips(spec, "single_submission", cls, 40, 7, variant=1).pnl)
    assert not np.array_equal(a.pnl, oc.class_trips(spec, "selection_on_null", cls, 40, 7).pnl)


def test_null_world_mean_trip_pnl_is_near_zero_and_above_bar_near_edge(spec):
    null = oc.class_trips(spec, "single_submission", spec.classes["null"], 4000, 0)
    above = oc.class_trips(spec, "single_submission", spec.classes["above_bar_sr8"], 4000, 0)
    assert abs(null.pnl.mean()) < 1.5  # standard error ~0.3 on ~20000 trips
    assert abs(above.pnl.mean() - 15.0) < 2.5  # standard error ~0.5
    assert null.counts.min() >= 1 and abs(null.counts.mean() - 5) < 0.2


def test_jackpot_day_adds_exactly_one_trip_of_jackpot_pts(spec):
    days = 60
    base = cw.draw_trips(
        spec.classes["null_wide"],
        days,
        cw.world_rng(spec.seed, "pathological_null", "jackpot_day", days, 3),
        spec.student_t_df,
    )
    world = oc.case_trips(spec, "jackpot_day", days, 3)
    assert len(world.pnl) == len(base.pnl) + 1 and world.counts.sum() == base.counts.sum() + 1
    assert (world.counts - base.counts).sum() == 1 and (world.counts - base.counts).min() == 0
    day = int(np.argmax(world.counts - base.counts))
    idx = int(world.counts[: day + 1].sum()) - 1  # last trip of that day
    assert world.pnl[idx] == 6000.0
    assert np.array_equal(np.delete(world.pnl, idx), base.pnl)
    payload = cw.build_payload(world, days, spec.cost_pts_per_trip, "t")
    assert payload["daily_pnl"][day]["trips"] == base.counts[day] + 1
    assert payload["n_fills"] == 2 * len(world.pnl)


def test_overlap_smoothed_keeps_per_trip_variance_and_is_autocorrelated(spec):
    days = 4000
    base = cw.draw_trips(
        spec.classes["null_wide"],
        days,
        cw.world_rng(spec.seed, "pathological_null", "overlap_smoothed", days, 0),
        spec.student_t_df,
    )
    world = oc.case_trips(spec, "overlap_smoothed", days, 0)
    assert np.array_equal(world.counts, base.counts) and len(world.pnl) == len(base.pnl)
    k = 500
    assert world.pnl[k] * math.sqrt(20) == pytest.approx(base.pnl[k - 19 : k + 1].sum())  # moving sum, window 20
    assert world.pnl[4] * math.sqrt(5) == pytest.approx(base.pnl[:5].sum())  # start: shorter window, same variance
    assert 0.85 < world.pnl.std() / 150.0 < 1.15
    lag1 = np.corrcoef(world.pnl[:-1], world.pnl[1:])[0, 1]
    assert lag1 > 0.8 and abs(np.corrcoef(base.pnl[:-1], base.pnl[1:])[0, 1]) < 0.05
    assert abs(world.pnl.mean()) < 5.0


def test_selection_picks_highest_total_and_rebuilt_winner_equals_that_variant(spec):
    cls, days, project = spec.classes["null"], 20, 0
    totals = oc.variant_totals(spec, cls, days, project, 8)
    independent = [oc.class_trips(spec, "selection_on_null", cls, days, project, v).pnl.sum() for v in range(8)]
    assert list(totals) == independent
    for n in (3, 8):
        winner = oc.select_winner(totals, n)
        assert totals[winner] == max(independent[:n]) and winner < n
    oc._init_worker(str(SPEC_PATH), spec.sha256, False)
    rows = oc._run_task(("e2", "null", days, project, project + 1, (3, 8)))
    assert [r["n_variants"] for r in rows] == [3, 8]
    for r in rows:
        assert r["total_pnl_pts"] == max(independent[: r["n_variants"]])
        assert r["index"] == project


# ------------------------------------------------------------------ statistics


def test_wilson_interval_matches_known_values():
    assert oc.wilson_interval(0, 1000)[1] == pytest.approx(0.0038, abs=5e-5)
    lo, hi = oc.wilson_interval(50, 100)
    assert (lo, hi) == pytest.approx((0.404, 0.596), abs=1e-3)
    assert oc.wilson_interval(0, 0) == (0.0, 1.0)


def _rows(n: int, passes: int) -> list[dict]:
    return [
        {
            "experiment": "e",
            "class_or_case": "c",
            "days": 60,
            "n_variants": None,
            "verdict": "PASS" if i < passes else "KILL",
        }
        for i in range(n)
    ]


def test_target_evaluation_uses_interval_bound_not_point_rate():
    truth = {"c": {"positive_edge": False, "meets_bar": False}}
    over = {"experiment": "e", "truth": {"positive_edge": False}}
    five = oc.evaluate_rule({"over": over, "rate_of": "PASS", "ceiling": 0.01}, _rows(1000, 5), truth)
    assert five["rate"] == 0.005 and five["wilson95"][1] > 0.01 and five["met"] is False
    zero = oc.evaluate_rule({"over": over, "rate_of": "PASS", "ceiling": 0.01}, _rows(1000, 0), truth)
    assert zero["met"] is True and (zero["count"], zero["denominator"]) == (0, 1000)
    # Floor: 81% observed is not enough at n=100 (lower bound ~0.72); 900/1000 is.
    assert oc.evaluate_rule({"over": over, "rate_of": "PASS", "floor": 0.8}, _rows(100, 81), truth)["met"] is False
    assert oc.evaluate_rule({"over": over, "rate_of": "PASS", "floor": 0.8}, _rows(1000, 900), truth)["met"] is True
    assert (
        oc.evaluate_rule({"over": {"experiment": "none"}, "rate_of": "PASS", "ceiling": 1.0}, _rows(5, 0), truth)["met"]
        is False
    )


# ------------------------------------------------------------------ run contract


def test_tiny_run_writes_four_files_verifies_manifest_and_repeats_byte_identical(tmp_path):
    spec_path = _tiny_spec(tmp_path)
    outs = [tmp_path / "run1", tmp_path / "run2", tmp_path / "run3"]
    assert oc.main(_argv(spec_path, outs[0], "--workers", "1")) == 0
    assert oc.main(_argv(spec_path, outs[1], "--workers", "1")) == 0
    assert oc.main(_argv(spec_path, outs[2], "--workers", "2")) == 0
    assert sorted(p.name for p in outs[0].iterdir()) == ["manifest.json", "run_info.json", "summary.json", "worlds.csv"]
    manifest = json.loads((outs[0] / "manifest.json").read_text())
    assert set(manifest["files"]) == {"summary.json", "worlds.csv", "run_info.json"}
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((outs[0] / name).read_bytes()).hexdigest() == digest
    summary = json.loads((outs[0] / "summary.json").read_text())
    assert summary["spec_sha256"] == hashlib.sha256(spec_path.read_bytes()).hexdigest()
    assert (
        summary["verdict_rules_version"] == VERDICT_RULES_VERSION
        and summary["usable"] is True
        and summary["scale"] == 1.0
    )
    assert summary["profile"]["path"].endswith("vm_ul6_strict_v2.yaml") and len(summary["profile"]["sha256"]) == 64
    assert {"single_submission", "selection_on_null", "pathological_null"} <= {
        c["experiment"] for c in summary["cells"]
    }
    lines = (outs[0] / "worlds.csv").read_text().splitlines()
    assert lines[0] == "experiment,class_or_case,days,index,n_variants,verdict,failing,total_pnl_pts,n_trips"
    assert len(lines) - 1 == summary["n_worlds_judged"]
    info = json.loads((outs[0] / "run_info.json").read_text())
    assert info["workers"] == 1 and "wall_time_s" in info and "git_commit" in info and "numpy" in info
    first = (outs[0] / "summary.json").read_bytes()
    assert (outs[1] / "summary.json").read_bytes() == first
    assert (outs[2] / "summary.json").read_bytes() == first  # worker count does not change a number
    assert (outs[2] / "worlds.csv").read_bytes() == (outs[0] / "worlds.csv").read_bytes()


def test_scaled_run_is_labelled_not_for_record(tmp_path):
    out = tmp_path / "scaled"
    assert oc.main(_argv(_tiny_spec(tmp_path), out, "--workers", "1", "--scale", "0.5")) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert summary["scale"] == 0.5 and summary["not_for_record"] is True
    assert oc._scaled(1000, 0.02) == 20 and oc._scaled(1, 0.001) == 1


def test_run_refuses_out_inside_repository_and_nonempty_out(tmp_path, monkeypatch, capsys):
    spec_path = _tiny_spec(tmp_path)
    inside = REPO_ROOT / "research" / "_capability_out_must_not_be_created"
    assert oc.main(_argv(spec_path, inside)) == 2 and not inside.exists()
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "keep.txt").write_text("x")
    assert oc.main(_argv(spec_path, busy)) == 2 and [p.name for p in busy.iterdir()] == ["keep.txt"]
    assert "refused" in capsys.readouterr().err
    # `python -m research capability judge-oc ...` reaches the same entry point.
    import research.__main__ as entry

    monkeypatch.setattr(sys, "argv", ["research", "capability", *_argv(spec_path, inside)])
    assert entry.main() == 2 and "judge-oc" in entry._USAGE


def test_invalid_verdict_marks_run_unusable_returns_3_and_still_writes_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(oc, "_judge", lambda payload: ("INVALID", ["replay_parity"], "replay_parity: boom"))
    out = tmp_path / "bad"
    assert oc.main(_argv(_tiny_spec(tmp_path), out, "--workers", "1")) == 3
    summary = json.loads((out / "summary.json").read_text())
    assert summary["usable"] is False and summary["n_invalid"] == summary["n_worlds_judged"] > 0
    assert summary["invariants"]["no_invalid"]["met"] is False
    assert summary["invalid_examples"][0]["detail"] == "replay_parity: boom"
    assert (out / "manifest.json").exists()
