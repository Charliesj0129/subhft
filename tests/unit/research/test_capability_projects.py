"""Judge benchmark v2 (spec judge_oc_v2): streams, selection, pathologies, procedures, truth, output contract.

None of these tests asserts what the real judge's pass / kill rates are; those are the measurement.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

import research.registry.capability_judge_oc as oc
import research.registry.capability_procedures as procs
import research.registry.capability_projects as cp
import research.registry.capability_streams as cs
from research.registry.capability_worlds import SpecError, Trips, calendar, smooth_overlap, world_rng

REPO_ROOT = Path(__file__).resolve().parents[3]
REAL_SPEC = REPO_ROOT / "config/research/capability/judge_oc_v2.yaml"


@pytest.fixture(scope="module")
def spec() -> cs.SpecV2:
    return cs.load_spec_v2(REAL_SPEC)


def _body() -> dict:
    return copy.deepcopy(yaml.safe_load(REAL_SPEC.read_text()))


def _write(tmp_path: Path, body: dict, name: str = "spec.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(body, sort_keys=False))
    return path


def _tiny_body(tmp_path: Path, families: tuple[str, ...] = ("null_wide", "tail_visible", "edge_sr5")) -> dict:
    """The real spec cut down to a handful of projects and short windows."""
    body = _body()
    body["families"] = {k: v for k, v in body["families"].items() if k in families}
    body["horizon_days"] = 80
    body["reference"] = {"k": 2, "days": 60, "truth_file": str(tmp_path / "truth.json")}
    cases = {k: v for k, v in body["experiments"]["pathological"]["cases"].items()}
    cases["jackpot_day"]["within_days"] = 30
    cases["best_window"]["window_days"] = 20
    body["experiments"] = {
        "honest": {"families": "all", "projects_per_family": 2},
        "selected": {
            "n_variants": 3,
            "discovery_days": [40],
            "projects_per_cell": 2,
            "pools": {"zoo": {"families": ["null_wide", "tail_visible"], "group": "selected_hidden"}},
        },
        "pathological": {"projects_per_case": 2, "cases": cases},
    }
    body["procedures"]["baselines"] = {"single_look": {"days": [40, 60]}, "sequential_looks": {"days": [60, 80]}}
    return body


def _write_truth(spec: cs.SpecV2, labels: dict[str, str], sha: str | None = None) -> None:
    fams = {n: {"label": label} for n, label in labels.items()}
    spec.truth_path.write_text(json.dumps({"spec_sha256": sha or spec.sha256, "families": fams}))


def _argv(spec_path: Path, out: Path, *extra: str) -> list[str]:
    return ["judge-oc-v2", "--spec", str(spec_path), "--out", str(out), *extra]


# ------------------------------------------------------------------ spec


def test_real_spec_loads_with_families_pools_cases_and_baselines(spec):
    assert spec.id == "judge_oc_v2" and spec.horizon_days == 250 and len(spec.families) == 20
    assert set(spec.pools) == {"null_wide", "tail_visible", "regime_short", "zoo"}
    assert set(spec.cases) == {"jackpot_day", "overlap_smoothed", "smoothed_marks", "best_window"}
    assert spec.single_look_days == (40, 60, 120, 250) and spec.sequential_days[-1] == 250
    assert spec.truth_path == REPO_ROOT / "config/research/capability/judge_oc_v2.truth.json"


def test_yaml_null_family_key_is_the_name_null(tmp_path):
    body = _tiny_body(tmp_path, ("null_wide",))
    body["families"] = {None: body["families"]["null_wide"]}
    body["experiments"] = {"honest": {"families": [None], "projects_per_family": 1}}
    loaded = cs.load_spec_v2(_write(tmp_path, body))
    assert list(loaded.families) == ["null"] and loaded.honest_families == ("null",)


def _mut(fn):
    def apply(body: dict) -> None:
        fn(body)

    return apply


BAD_SPECS = {
    "schema": lambda b: b.update(schema="capability_judge_oc.v1"),
    "unknown_experiment": lambda b: b["experiments"].update(surprise={}),
    "tail_loss_and_decay": lambda b: b["families"]["tail_visible"].update(decay={"to": 0.5, "over_days": 10}),
    "regime_bad_and_tail_loss": lambda b: b["families"]["regime_short"].update(
        tail={"prob_per_day": 0.1, "pnl_pts": -5}
    ),
    "missing_positive_edge": lambda b: b["families"]["null_wide"].update(truth={"visible": True}),
    "no_edge_without_visible": lambda b: b["families"]["null_wide"].update(truth={"positive_edge": False}),
    "pool_undeclared_family": lambda b: b["experiments"]["selected"]["pools"]["zoo"].update(families=["nope"]),
    "case_undeclared_family": lambda b: b["experiments"]["pathological"]["cases"]["jackpot_day"].update(
        base_family="nope"
    ),
    "case_two_kinds": lambda b: b["experiments"]["pathological"]["cases"]["overlap_smoothed"].update(window_days=10),
    "case_no_kind": lambda b: b["experiments"]["pathological"]["cases"]["overlap_smoothed"].pop("overlap"),
    "rule_no_bound": lambda b: b["metrics"]["targets"]["power"].pop("floor"),
    "rule_two_bounds": lambda b: b["metrics"]["targets"]["power"].update(ceiling=0.5),
    "rule_unknown_group": lambda b: b["metrics"]["targets"]["power"]["over"].update(group="nope"),
    "rule_unknown_outcome": lambda b: b["metrics"]["targets"]["power"].update(rate_of="MAYBE"),
    "rule_bad_when": lambda b: b["metrics"]["targets"]["pass_after_loss_onset"].update(when={"foo": 1}),
}


@pytest.mark.parametrize("name", sorted(BAD_SPECS))
def test_load_spec_v2_rejects_malformed_spec(tmp_path, name):
    body = _tiny_body(tmp_path, ("null_wide", "tail_visible", "regime_short", "edge_sr5"))
    body["experiments"]["selected"]["pools"]["zoo"]["families"] = ["null_wide"]
    BAD_SPECS[name](body)
    with pytest.raises(SpecError):
        cs.load_spec_v2(_write(tmp_path, body))


# ------------------------------------------------------------------ streams


def _rng(spec, family="null_wide", index=0):
    return world_rng(spec.seed, "honest", family, 0, index, 0)


def test_same_keys_give_identical_stream_and_other_index_differs(spec):
    a, b, c = (cs.honest_stream(spec, "tail_visible", i) for i in (0, 0, 1))
    assert np.array_equal(a.pnl, b.pnl) and np.array_equal(a.counts, b.counts) and a.loss_onset_day == b.loss_onset_day
    assert not (len(a.pnl) == len(c.pnl) and np.array_equal(a.pnl, c.pnl))


def test_decay_onset_is_first_one_based_day_with_nonpositive_decay(spec):
    # decay_d = 1 - 2.2 * d / 250 (d 0-based) first <= 0 at d = 114, i.e. 1-based day 115.
    fam = spec.families["decay"]
    first = next(d + 1 for d in range(250) if 1 + (fam.decay_to - 1) * min(d / fam.decay_over_days, 1) <= 0)
    assert cs.honest_stream(spec, "decay", 0).loss_onset_day == first == 115


def test_tail_onset_is_first_hit_day_and_tail_trip_is_that_days_last_trip(spec):
    s = cs.honest_stream(spec, "tail_visible", 0)
    ends = np.cumsum(s.counts)
    hit_days = [d for d in range(s.days) if s.pnl[ends[d] - 1] == -1237.5]
    assert hit_days and s.loss_onset_day == hit_days[0] + 1
    assert int((s.pnl == -1237.5).sum()) == len(hit_days)
    assert cs.honest_stream(spec, "edge_lottery", 0).loss_onset_day is None  # a positive tail is no loss onset


def test_regime_state_follows_draw_order_and_onset_is_first_bad_day(spec):
    fam = dataclasses.replace(spec.families["regime_short"], edge_pts=100.0, trip_sd_pts=1e-9, regime_mean_days=5.0)
    rng = world_rng(1, "x", "y", 0, 0, 0)
    ref = world_rng(1, "x", "y", 0, 0, 0)
    u0, flips = ref.random(), ref.random(200)
    bad, state = [], u0 < 0.5
    for d in range(200):
        state = (not state) if d > 0 and flips[d] < 1 / 5.0 else state
        bad.append(state)
    s = cs.draw_stream(fam, 200, rng, 4.0)
    assert np.all(np.sign(s.daily_pnl() / s.counts) == np.where(bad, -1.0, 1.0))
    assert s.loss_onset_day == (bad.index(True) + 1 if any(bad) else None)


def test_draw_order_is_vol_then_counts_then_t_then_tail(spec):
    base = spec.families["vol_cluster_null"]
    fam = dataclasses.replace(base, count_dispersion=2.0, edge_pts=3.0, tail_prob=0.3, tail_pnl_pts=-50.0)
    days, key = 30, (5, "x", "order", 0, 0, 0)
    got, ref = cs.draw_stream(fam, days, world_rng(*key), 4.0), world_rng(*key)
    sigma, rho = base.vol_sigma, base.vol_rho
    eps = ref.standard_normal(days)
    x = [sigma * eps[0]]
    for d in range(1, days):
        x.append(rho * x[-1] + np.sqrt(1 - rho**2) * sigma * eps[d])
    v = np.exp(np.array(x) - sigma**2)
    counts = np.maximum(1, ref.negative_binomial(2.0, 2.0 / (2.0 + base.trips_per_day), size=days))
    t = ref.standard_t(4.0, size=int(counts.sum())) / np.sqrt(2.0)
    pnl = 3.0 + base.trip_sd_pts * np.repeat(v, counts) * t
    hits = ref.random(days) < 0.3
    pnl = np.insert(pnl, np.cumsum(counts)[np.flatnonzero(hits)], -50.0)
    assert np.array_equal(got.counts, counts + hits) and np.allclose(got.pnl, pnl, rtol=0, atol=1e-9)
    assert got.loss_onset_day == int(np.argmax(hits)) + 1


def test_long_streams_match_declared_moments(spec):
    vol = dataclasses.replace(
        spec.families["vol_cluster_null"], edge_pts=0.0, trip_sd_pts=1.0, trips_per_day=1.0, student_t_df=200.0
    )
    s = cs.draw_stream(vol, 100_000, world_rng(7, "t", "vol", 0, 0, 0), 4.0)
    assert abs(float(np.mean(s.pnl**2)) - 1.0) < 0.3  # E[v^2] = 1
    nb = spec.families["null_fat_overdisp"]
    counts = cs.draw_stream(nb, 100_000, world_rng(7, "t", "nb", 0, 0, 0), 4.0).counts
    floor_gain = (1.5 / (1.5 + 8.0)) ** 1.5  # P(0) trips, raised to 1 by the max(1, .) floor
    assert abs(float(counts.mean()) - (8.0 + floor_gain)) < 0.3 and counts.min() >= 1
    hidden = cs.draw_stream(spec.families["tail_hidden"], 200_000, world_rng(7, "t", "th", 0, 0, 0), 4.0)
    assert float(hidden.daily_pnl().mean()) < 0.0


# ------------------------------------------------------------------ window payload


def test_window_payload_uses_true_dates_and_window_totals():
    s = cs.Stream(counts=np.array([1, 2, 3, 2, 1]), pnl=np.arange(1.0, 10.0))
    p = cs.window_payload(s, 2, 4, 2.0, "x")
    assert [r["date"] for r in p["daily_pnl"]] == list(calendar(4)[1:])
    assert p["n_trading_days"] == 3 and [r["trips"] for r in p["daily_pnl"]] == [2, 3, 2]
    assert p["pnl_pts"] == float(s.pnl[1:8].sum()) == sum(r["pnl_pts"] for r in p["daily_pnl"])
    assert p["trade_pnl"] == s.pnl[1:8].tolist() and p["n_fills"] == 14
    assert cs.window_payload(s, 1, 2, 2.0, "x")["daily_pnl"][0]["date"] == calendar(2)[0]


# ------------------------------------------------------------------ view and procedures


def _stream(days: int = 10) -> cs.Stream:
    return cs.Stream(counts=np.full(days, 2, dtype=np.int64), pnl=np.arange(2.0 * days))


def _project(judge_fn, horizon=10, registered_day=0) -> procs.Project:
    return procs.Project(_stream(horizon), horizon, judge_fn, registered_day=registered_day)


def _scripted(script: dict[int, str]):
    """Verdict by the last day of the judged window (the payload's n_trading_days when it starts at day 1)."""
    return lambda payload: ([{"name": "g"}], script.get(payload["n_trading_days"], "INCONCLUSIVE"), ())


@pytest.mark.parametrize(("last", "first"), [(11, 1), (5, 0), (5, 6), (0, 1)])
def test_view_rejects_windows_outside_the_horizon_or_inverted(last, first):
    view = procs.ProjectView(_project(_scripted({})))
    with pytest.raises(ValueError):
        view.judge(last, first)
    with pytest.raises(ValueError):
        view.payload(last, first)
    assert view.max_day_seen == 0 and view.n_calls == 0


def test_view_counts_distinct_windows_and_tracks_largest_day():
    view = procs.ProjectView(_project(_scripted({})))
    view.judge(4)
    view.judge(4)
    view.judge(6, first_day=2)
    view.payload(9)
    assert view.n_calls == 2 and view.max_day_seen == 9
    assert view.payload(3)["n_trading_days"] == 3


def test_memo_is_shared_between_views_and_judge_runs_once():
    calls = []
    project = _project(lambda p: (calls.append(p["n_trading_days"]) or ([], "PASS", ())))
    first, second = procs.ProjectView(project), procs.ProjectView(project)
    assert first.judge(5).verdict == second.judge(5).verdict == "PASS"
    assert calls == [5] and first.n_calls == second.n_calls == 1 and len(project.memo) == 1


def test_view_exposes_registered_day_read_only():
    view = procs.ProjectView(_project(_scripted({}), registered_day=40))
    assert view.registered_day == 40
    with pytest.raises(AttributeError):
        view.registered_day = 0  # type: ignore[misc]


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [("PASS", "PASS"), ("KILL", "KILL"), ("INCONCLUSIVE", "OPEN"), ("NEEDS-MORE-DAYS", "OPEN"), ("INVALID", "OPEN")],
)
def test_single_look_maps_pass_and_kill_and_everything_else_is_open(verdict, expected):
    project = _project(_scripted({6: verdict}))
    out = procs.run_procedure("single_look@6", procs.single_look(6), project)
    assert out.outcome == expected and out.n_calls == 1
    assert out.decision_day == (6 if expected != "OPEN" else None)


@pytest.mark.parametrize(
    ("script", "outcome", "day", "calls"),
    [
        ({4: "PASS", 6: "KILL"}, "PASS", 4, 1),
        ({4: "INCONCLUSIVE", 6: "KILL", 8: "PASS"}, "KILL", 6, 2),
        ({}, "OPEN", None, 3),
    ],
)
def test_sequential_stops_at_first_decision_and_harness_sets_decision_day(script, outcome, day, calls):
    out = procs.run_procedure("sequential_looks", procs.sequential_looks([4, 6, 10]), _project(_scripted(script)))
    assert (out.outcome, out.decision_day, out.n_calls) == (outcome, day, calls)


def test_procedure_returning_unknown_outcome_is_rejected_and_extra_registry_resolves(spec, monkeypatch):
    monkeypatch.setattr(procs, "EXTRA_PROCEDURES", {})

    @procs.register("always_open")
    def always_open(view: procs.ProjectView) -> str:
        return "OPEN"

    assert list(procs.resolve_procedures(spec, ["always_open", "single_look@60"])) == ["always_open", "single_look@60"]
    assert "always_open" not in procs.resolve_procedures(spec)
    out = procs.run_procedure("always_open", always_open, _project(_scripted({})))
    assert (out.outcome, out.decision_day, out.n_calls) == ("OPEN", None, 0)
    with pytest.raises(ValueError):
        procs.run_procedure("bad", lambda view: "MAYBE", _project(_scripted({})))
    with pytest.raises(SpecError):
        procs.resolve_procedures(spec, ["no_such_procedure"])


def test_baselines_come_from_the_spec(spec):
    names = list(procs.baseline_procedures(spec))
    assert names == ["single_look@40", "single_look@60", "single_look@120", "single_look@250", "sequential_looks"]


# ------------------------------------------------------------------ selection


def test_winner_index_takes_highest_and_lowest_index_on_a_tie():
    assert cs.winner_index([1.0, 3.0, 3.0, 2.0]) == 1 and cs.winner_index([5.0]) == 0


def test_daily_sharpe_is_mean_over_sample_sd_of_first_days():
    s = cs.Stream(counts=np.array([1, 1, 1, 1]), pnl=np.array([1.0, 3.0, 5.0, -100.0]))
    assert cs.daily_sharpe(s, 3) == pytest.approx(3.0 / np.std([1.0, 3.0, 5.0], ddof=1))


def test_selected_stream_is_highest_sharpe_variant_and_pools_rotate(spec):
    pool = spec.pools["zoo"]
    assert [cs.pool_family(pool, v) for v in (0, 7, 8, 9)] == ["null_wide", "decay", "null_wide", "tail_visible"]
    streams = [
        cs.draw_stream(
            spec.families[cs.pool_family(pool, v)], 250, world_rng(spec.seed, "selected", "zoo", 60, 3, v), 4.0
        )
        for v in range(100)
    ]
    best = cs.winner_index([cs.daily_sharpe(s, 60) for s in streams])
    got, variant = cs.selected_stream(spec, "zoo", 60, 3)
    assert variant == best and np.array_equal(got.pnl, streams[best].pnl)


def test_selected_stream_tie_goes_to_lowest_variant_and_draws_pool_families(spec, monkeypatch):
    seen = []

    def fake(family, days, rng, default_df):
        seen.append(family.name)
        return cs.Stream(counts=np.ones(days, dtype=np.int64), pnl=np.arange(float(days)))

    monkeypatch.setattr(cs, "draw_stream", fake)
    _, variant = cs.selected_stream(spec, "zoo", 60, 0)
    assert variant == 0 and seen == [cs.pool_family(spec.pools["zoo"], v) for v in range(100)]


# ------------------------------------------------------------------ pathological cases


def test_jackpot_is_last_trip_of_a_day_within_the_first_days():
    s = cs.Stream(counts=np.full(10, 2, dtype=np.int64), pnl=np.zeros(20))
    for seed in range(40):
        out = cs.add_jackpot_within(s, np.random.default_rng(seed), 6000.0, 3)
        day = int(np.argmax(out.counts != 2))
        assert day < 3 and out.counts[day] == 3 and out.pnl[int(out.counts[: day + 1].sum()) - 1] == 6000.0
        assert out.pnl.sum() == 6000.0 and (out.counts != 2).sum() == 1


def test_smoothed_marks_report_trailing_window_mean_split_over_the_days_trips():
    s = cs.Stream(counts=np.array([1, 2, 1, 1]), pnl=np.array([4.0, 2.0, 4.0, 6.0, 8.0]))
    out = cs.smooth_marks(s, 2)  # daily 4, 6, 6, 8 -> reported 2, 5, 6, 7
    assert out.pnl.tolist() == [2.0, 2.5, 2.5, 6.0, 7.0] and np.array_equal(out.counts, s.counts)


def test_best_window_start_is_highest_total_among_allowed_starts_and_first_on_a_tie():
    daily = np.array([1.0, 1.0, 5.0, 5.0, 1.0, 1.0, 100.0, 100.0])
    s = cs.Stream(counts=np.ones(8, dtype=np.int64), pnl=daily)
    assert cs.best_window_start(s, 2, 6) == 2  # starts 0..4 only; the 100s at days 6, 7 are out of range
    flat = cs.Stream(counts=np.ones(8, dtype=np.int64), pnl=np.zeros(8))
    assert cs.best_window_start(flat, 2, 6) == 0


def test_pathological_streams_apply_their_case_to_the_base_draw(tmp_path):
    spec = cs.load_spec_v2(_write(tmp_path, _tiny_body(tmp_path)))
    base = cs.draw_stream(
        spec.families["null_wide"], 80, world_rng(spec.seed, "pathological", "overlap_smoothed", 0, 1, 0), 4.0
    )
    over = cs.pathological_stream(spec, "overlap_smoothed", 1)
    assert np.array_equal(over.pnl, smooth_overlap(Trips(base.counts, base.pnl), 20).pnl)
    marks = cs.pathological_stream(spec, "smoothed_marks", 1)
    base2 = cs.draw_stream(
        spec.families["null_wide"], 80, world_rng(spec.seed, "pathological", "smoothed_marks", 0, 1, 0), 4.0
    )
    assert np.array_equal(marks.pnl, cs.smooth_marks(base2, 10).pnl)
    rng = world_rng(spec.seed, "pathological", "best_window", 0, 1, 0)
    wide = cs.draw_stream(spec.families["null_wide"], 160, rng, 4.0)
    start = cs.best_window_start(wide, 20, 80)
    window = cs.pathological_stream(spec, "best_window", 1)
    assert window.days == 80 and np.array_equal(window.pnl, wide.slice_days(start, start + 80).pnl)
    jack = cs.pathological_stream(spec, "jackpot_day", 1)
    assert (
        jack.days == 80
        and int(jack.counts.sum())
        == int(
            cs.draw_stream(
                spec.families["null_wide"], 80, world_rng(spec.seed, "pathological", "jackpot_day", 0, 1, 0), 4.0
            ).counts.sum()
        )
        + 1
    )


# ------------------------------------------------------------------ registered day


def test_each_experiment_sets_the_registered_day_as_stated(tmp_path, monkeypatch):
    path = _write(tmp_path, _tiny_body(tmp_path))
    spec = cs.load_spec_v2(path)
    monkeypatch.setattr(cp, "_judge_payload", lambda payload: ([], "INCONCLUSIVE", ()))
    cp._init_worker(str(path), spec.sha256, False, tuple(procs.baseline_procedures(spec)))
    rows = [r for t in cp.build_tasks(spec, 1.0) for r in cp._run_task(t)["rows"]]
    got = {(r["experiment"], r["name"]): r["registered_day"] for r in rows}
    assert got == {
        ("honest", "null_wide"): 0,
        ("honest", "tail_visible"): 0,
        ("honest", "edge_sr5"): 0,
        ("selected", "zoo"): 40,
        ("pathological", "jackpot_day"): 30,
        ("pathological", "best_window"): 20,
        ("pathological", "overlap_smoothed"): 0,
        ("pathological", "smoothed_marks"): 0,
    }
    assert len(rows) == 2 * 8 * 3  # projects x procedures


# ------------------------------------------------------------------ truth


def _run_truth_with(tmp_path, monkeypatch, script: dict[str, list[str]]):
    body = _tiny_body(tmp_path, ("null_wide",))
    for n in script:
        body["families"][n] = {**copy.deepcopy(_body()["families"]["edge_sr5"])}
    body["experiments"] = {"honest": {"families": ["null_wide"], "projects_per_family": 1}}
    path = _write(tmp_path, body)
    queues = {f"reference:{n}": list(v) for n, v in script.items()}
    monkeypatch.setattr(
        cp,
        "_judge_payload",
        lambda p: ([], (v := queues[p["strategy_name"]].pop(0)), () if v == "PASS" else ("gate_x",)),
    )
    return path, cp.run_truth_v2(path, workers=1)


def test_truth_labels_all_pass_meets_bar_none_sub_bar_mixed_boundary(tmp_path, monkeypatch):
    script = {"fam_all": ["PASS", "PASS"], "fam_none": ["KILL", "INCONCLUSIVE"], "fam_mix": ["PASS", "KILL"]}
    path, rc = _run_truth_with(tmp_path, monkeypatch, script)
    record = json.loads((tmp_path / "truth.json").read_text())
    assert rc == 0 and {n: f["label"] for n, f in record["families"].items()} == {
        "fam_all": "meets_bar",
        "fam_none": "sub_bar",
        "fam_mix": "boundary",
    }
    assert record["families"]["fam_mix"]["pass_count"] == 1
    assert record["families"]["fam_none"]["failing_gate_counts"] == {"gate_x": 2}
    assert record["families"]["fam_none"]["verdict_counts"] == {"INCONCLUSIVE": 1, "KILL": 1}
    spec = cs.load_spec_v2(path)
    assert record["spec_sha256"] == spec.sha256 and (record["k"], record["days"]) == (2, 60)
    assert set(record) == {
        "spec_id", "spec_sha256", "profile_sha256", "verdict_rules_version",
        "judge_git_commit", "judge_git_dirty", "k", "days", "families",
    }  # fmt: skip


def test_truth_refuses_to_overwrite_and_invalid_reference_writes_no_file(tmp_path, monkeypatch, capsys):
    path, rc = _run_truth_with(tmp_path, monkeypatch, {"fam_a": ["PASS", "PASS"]})
    before = (tmp_path / "truth.json").read_bytes()
    assert rc == 0 and cp.run_truth_v2(path, workers=1) == 2
    assert (tmp_path / "truth.json").read_bytes() == before and "already exists" in capsys.readouterr().err
    (tmp_path / "truth.json").unlink()
    _, rc = _run_truth_with(tmp_path, monkeypatch, {"fam_a": ["PASS", "INVALID"]})
    assert rc == 3 and not (tmp_path / "truth.json").exists()


def test_run_refuses_missing_truth_file_and_spec_sha_mismatch(tmp_path, capsys):
    path = _write(tmp_path, _tiny_body(tmp_path))
    spec = cs.load_spec_v2(path)
    out = tmp_path / "out"
    assert cp.run_judge_oc_v2(path, out, workers=1) == 2 and "truth file" in capsys.readouterr().err
    _write_truth(spec, {"edge_sr5": "meets_bar"}, sha="0" * 64)
    assert cp.run_judge_oc_v2(path, out, workers=1) == 2 and "another spec" in capsys.readouterr().err
    assert not out.exists()


# ------------------------------------------------------------------ metric rules


def _row(outcome, *, decision_day=None, onset=None, group="no_edge_hidden", experiment="honest", procedure="p"):
    return {
        "experiment": experiment, "name": "f", "discovery_days": None, "index": 0, "procedure": procedure,
        "outcome": outcome, "decision_day": decision_day, "n_calls": 1, "loss_onset_day": onset,
        "registered_day": 0, "failing": [], "group": group,
    }  # fmt: skip


def test_ceiling_and_floor_are_judged_on_the_wilson_bound_not_the_point_rate():
    ceiling = {"over": {"experiment": "honest"}, "rate_of": "PASS", "ceiling": 0.01}
    assert cp.evaluate_rule(ceiling, [_row("KILL")] * 1000)["met"] is True
    assert cp.evaluate_rule(ceiling, [_row("KILL")] * 100)["met"] is False  # 0/100: upper bound 3.7%
    floor = {"over": {"group": "no_edge_hidden"}, "rate_of": ["KILL"], "floor": 0.8}
    assert cp.evaluate_rule(floor, [_row("KILL")] * 1000)["met"] is True
    assert cp.evaluate_rule(floor, [_row("KILL")] * 80 + [_row("OPEN")] * 20)["met"] is False


def test_equals_rule_needs_exact_rate_and_empty_selection_is_never_met():
    rule = {"over": {"experiment": "honest"}, "rate_of": ["PASS", "KILL"], "equals": 0}
    assert cp.evaluate_rule(rule, [_row("OPEN")] * 3)["met"] is True
    assert cp.evaluate_rule(rule, [_row("OPEN"), _row("KILL")])["met"] is False
    empty = cp.evaluate_rule({"over": {"group": "meets_bar"}, "rate_of": "PASS", "ceiling": 0.5}, [_row("PASS")])
    assert (empty["met"], empty["denominator"], empty["rate"]) == (False, 0, None)


def test_when_narrows_the_count_but_not_the_denominator():
    rows = [
        _row("PASS", decision_day=100, onset=50),  # 50 days after onset: counted
        _row("PASS", decision_day=100, onset=90),  # 10 days: not counted
        _row("PASS", decision_day=100, onset=None),  # no onset: not counted
        _row("PASS", decision_day=60, onset=40),  # exactly 20: counted
        _row("KILL", decision_day=100, onset=10),
    ]
    rule = {"rate_of": "PASS", "ceiling": 0.5, "when": {"decision_day_minus_loss_onset_at_least": 20}}
    out = cp.evaluate_rule(rule, rows)
    assert (out["count"], out["denominator"]) == (2, 5)


def test_invariant_naming_an_unscored_procedure_is_not_evaluated_and_does_not_fail_the_bar(tmp_path):
    spec = cs.load_spec_v2(_write(tmp_path, _tiny_body(tmp_path)))
    metrics = {
        "targets": {"t": {"over": {"experiment": "honest"}, "rate_of": "PASS", "ceiling": 0.5}},
        "invariants": {
            "no_invalid": {"equals": 0},
            "floor": {"procedure": "single_look@40", "rate_of": ["PASS", "KILL"], "equals": 0},
        },
    }
    spec = dataclasses.replace(spec, metrics=metrics)
    rows = [_row("KILL")] * 1000
    out = cp.summarize_procedure(spec, rows, {"p": rows}, 0, 5)
    assert out["invariants"]["floor"] == {"procedure": "single_look@40", "met": None, "not_evaluated": True}
    assert out["meets_dev_bar"] is True
    scored = {"p": rows, "single_look@40": [_row("PASS", procedure="single_look@40")]}
    out = cp.summarize_procedure(spec, rows, scored, 0, 5)
    assert out["invariants"]["floor"]["met"] is False and out["meets_dev_bar"] is False
    assert cp.summarize_procedure(spec, rows, {"p": rows}, 1, 5)["meets_dev_bar"] is False  # an INVALID call


# ------------------------------------------------------------------ end to end


@pytest.fixture(scope="module")
def tiny(tmp_path_factory) -> Path:
    """A tiny spec with a truth file written by the real harness (4 reference judge calls)."""
    d = tmp_path_factory.mktemp("v2")
    path = _write(d, _tiny_body(d))
    assert cp.run_truth_v2(path, workers=1) == 0
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_tiny_run_writes_four_files_verifies_manifest_and_is_independent_of_worker_count(tiny, tmp_path, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    assert oc.main(_argv(tiny, a, "--workers", "1")) == 0
    assert oc.main(_argv(tiny, b, "--workers", "2")) == 0
    assert "judge-oc-v2" in capsys.readouterr().out
    manifest = json.loads((a / "manifest.json").read_text())
    assert set(manifest["files"]) == {"summary.json", "projects.csv", "run_info.json"}
    assert all(_sha(a / n) == h for n, h in manifest["files"].items())
    for name in ("summary.json", "projects.csv"):
        assert (a / name).read_bytes() == (b / name).read_bytes()
    info = json.loads((a / "run_info.json").read_text())
    assert info["workers"] == 1 and {"git_commit", "git_dirty", "python", "numpy", "wall_time_s"} <= set(info)
    summary = json.loads((a / "summary.json").read_text())
    assert summary["usable"] is True and summary["not_for_record"] is False and summary["n_projects"] == 16
    assert summary["truth_file_sha256"] == _sha(cs.load_spec_v2(tiny).truth_path)
    assert summary["procedures"] == ["single_look@40", "single_look@60", "sequential_looks"]
    assert summary["procedures_module_sha256"] == _sha(Path(procs.__file__)) and len(summary["limitations"]) == 4
    assert summary["family_groups"]["null_wide"] == "no_edge_visible"
    assert (
        summary["case_groups"]["jackpot_day"] == "pathological" and summary["pool_groups"]["zoo"] == "selected_hidden"
    )
    one = summary["by_procedure"]["single_look@60"]
    assert {"targets", "invariants", "meets_dev_bar", "groups", "cells"} <= set(one)
    assert set(one["targets"]) == set(cs.load_spec_v2(tiny).metrics["targets"])
    assert (
        "failing_gates" in one["cells"][0]
        and "failing_gates" not in summary["by_procedure"]["sequential_looks"]["cells"][0]
    )
    header, *lines = (a / "projects.csv").read_text().splitlines()
    assert header.split(",") == list(cp.CSV_COLUMNS) and header.split(",")[-3:-1] == [
        "loss_onset_day",
        "registered_day",
    ]
    keys = [(f[0], f[1], int(f[3] or 0), int(f[4]), f[5]) for f in (ln.split(",") for ln in lines)]
    assert len(lines) == 16 * 3 and keys == sorted(keys)


def test_scale_and_procedure_selection_mark_run_and_leave_unscored_invariant_not_evaluated(tiny, tmp_path):
    out = tmp_path / "s"
    assert oc.main(_argv(tiny, out, "--workers", "1", "--scale", "2", "--procedures", "sequential_looks")) == 0
    summary = json.loads((out / "summary.json").read_text())
    assert (
        summary["not_for_record"] is True
        and summary["n_projects"] == 32
        and summary["procedures"] == ["sequential_looks"]
    )
    floor = summary["by_procedure"]["sequential_looks"]["invariants"]["no_decision_below_sample_floor"]
    assert floor["met"] is None and floor["not_evaluated"] is True
    assert oc.main(_argv(tiny, tmp_path / "u", "--procedures", "nope")) == 2


def test_run_refuses_out_inside_repository_and_nonempty_out(tiny, tmp_path):
    inside = REPO_ROOT / "capability_v2_should_not_exist"
    assert oc.main(_argv(tiny, inside)) == 2 and not inside.exists()
    full = tmp_path / "full"
    full.mkdir()
    (full / "x").write_text("x")
    assert oc.main(_argv(tiny, full)) == 2


def test_invalid_verdict_marks_run_unusable_returns_3_and_still_writes_outputs(tiny, tmp_path, monkeypatch):
    monkeypatch.setattr(
        cp, "_judge_payload", lambda p: ([{"name": "replay_parity", "details": "boom"}], "INVALID", ("replay_parity",))
    )
    out = tmp_path / "bad"
    assert oc.main(_argv(tiny, out, "--workers", "1")) == 3
    summary = json.loads((out / "summary.json").read_text())
    assert summary["usable"] is False and summary["n_invalid"] == summary["n_judge_calls"] > 0
    assert summary["invalid_examples"][0]["detail"] == "replay_parity: boom"
    assert all(
        p["invariants"]["no_invalid"]["met"] is False and p["meets_dev_bar"] is False
        for p in summary["by_procedure"].values()
    )
    assert (out / "manifest.json").exists()


def test_cli_entry_registers_v2_subcommands_in_usage_and_dispatches(tiny, tmp_path, monkeypatch):
    import research.__main__ as entry

    assert "judge-oc-v2" in entry._USAGE and "judge-oc-v2-truth" in entry._USAGE
    monkeypatch.setattr(sys, "argv", ["research", "capability", *_argv(tiny, REPO_ROOT / "capability_v2_never")])
    assert entry.main() == 2


# ------------------------------------------------------------------ confirmed_pass (PASS protocol v1)

_LOOKS = (60, 80, 100, 120, 140)
_CALENDAR = calendar(400)


def _window_of(payload: dict) -> tuple[int, int]:
    first = _CALENDAR.index(payload["daily_pnl"][0]["date"]) + 1
    return first, first + payload["n_trading_days"] - 1


def _rule(whole, fresh="PASS"):
    """Verdict by window: ``whole`` (a verdict, or a function of the last day) for windows starting at day 1."""

    def rule(first: int, last: int) -> str:
        if first == 1:
            return whole(last) if callable(whole) else whole
        return fresh

    return rule


def _daily_project(values, rule, registered_day: int = 0) -> procs.Project:
    """One trip per day, so the payload's daily pnl is ``values``; the judge is scripted by window."""
    pnl = np.asarray(values, dtype=np.float64)
    stream = cs.Stream(counts=np.ones(len(pnl), dtype=np.int64), pnl=pnl)

    def judge(payload):
        return [{"name": "g"}], rule(*_window_of(payload)), ()

    return procs.Project(stream, len(pnl), judge, registered_day=registered_day)


def _edge_after(n: int, head: int, tail_mean: float, seed: int = 11) -> np.ndarray:
    """``n`` daily values of unit noise whose days after ``head`` have mean ``tail_mean``."""
    values = np.random.default_rng(seed).normal(0.0, 1.0, n)
    values[head:] += tail_mean
    return values


def _run(days, project: procs.Project) -> procs.Outcome:
    return procs.run_procedure("confirmed_pass", procs.confirmed_pass(days), project)


def _fresh_keys(project: procs.Project) -> set[tuple[int, int]]:
    return {key for key in project.memo if key[0] != 1}


@pytest.mark.parametrize("verdict", ["INCONCLUSIVE", "NEEDS-MORE-DAYS"])
def test_confirmed_pass_is_open_when_the_whole_sample_never_passes(verdict):
    project = _daily_project(_edge_after(140, 0, 1.0), _rule(verdict))
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)
    assert set(project.memo) == {(1, day) for day in _LOOKS}


@pytest.mark.parametrize("pass_before_kill", [False, True])
def test_confirmed_pass_kills_at_the_first_whole_sample_kill_and_stops_looking(pass_before_kill):
    first = "PASS" if pass_before_kill else "INCONCLUSIVE"
    rule = _rule(lambda last: {60: first, 80: "KILL", 100: "PASS"}.get(last, "PASS"))
    project = _daily_project(_edge_after(140, 60, 1.0), rule)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("KILL", 80)
    assert set(project.memo) == {(1, 60), (1, 80)}


@pytest.mark.parametrize("registered_day", [0, 60])
@pytest.mark.parametrize("days", [(60,), (60, 80), (60, 99)])
def test_confirmed_pass_is_not_pass_at_the_first_whole_pass_or_before_the_persistence_window_opens(
    days, registered_day
):
    project = _daily_project(_edge_after(140, 60, 1.0), _rule("PASS"), registered_day=registered_day)
    out = _run(days, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)


@pytest.mark.parametrize(("days", "outcome"), [((60, 99), "OPEN"), ((60, 100), "PASS")])
def test_confirmed_pass_needs_the_persistence_window_to_hold_the_minimum_days(days, outcome):
    out = _run(days, _daily_project(_edge_after(140, 60, 1.0), _rule("PASS")))
    assert out.outcome == outcome


def test_confirmed_pass_with_nothing_registered_passes_at_the_first_look_after_the_persistence_window_opens():
    project = _daily_project(_edge_after(140, 60, 1.0), _rule("PASS"))
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("PASS", 100)
    assert set(project.memo) == {(1, 60), (1, 80), (1, 100)}  # no fresh window is ever judged at registered_day 0


@pytest.mark.parametrize("tail_mean", [0.0, -0.5])
def test_confirmed_pass_stays_open_when_days_after_the_provisional_look_have_no_positive_edge(tail_mean):
    project = _daily_project(_edge_after(140, 60, tail_mean), _rule("PASS"))
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)
    assert set(project.memo) == {(1, day) for day in _LOOKS}


@pytest.mark.parametrize(
    ("fresh", "outcome", "day", "fresh_windows"),
    [
        ("PASS", "PASS", 100, {(61, 100)}),
        ("NEEDS-MORE-DAYS", "OPEN", None, {(61, 100), (61, 120), (61, 140)}),
        ("INCONCLUSIVE", "OPEN", None, {(61, 100), (61, 120), (61, 140)}),
    ],
)
def test_confirmed_pass_after_registration_needs_the_fresh_window_to_pass(fresh, outcome, day, fresh_windows):
    project = _daily_project(_edge_after(140, 60, 1.0), _rule("PASS", fresh), registered_day=60)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == (outcome, day)
    assert _fresh_keys(project) == fresh_windows  # none at day 80: the persistence window is not open yet


def test_confirmed_pass_judges_the_fresh_window_only_where_whole_sample_passed():
    rule = _rule(lambda last: "INCONCLUSIVE" if last == 100 else "PASS")
    project = _daily_project(_edge_after(140, 60, 1.0), rule, registered_day=60)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("PASS", 120)
    assert _fresh_keys(project) == {(61, 120)}


def test_confirmed_pass_judges_the_fresh_window_only_where_persistence_passed():
    project = _daily_project(_edge_after(140, 60, -0.5), _rule("PASS"), registered_day=60)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)
    assert _fresh_keys(project) == set()


def test_confirmed_pass_fresh_window_starts_after_registration_while_persistence_starts_after_the_provisional_look():
    rule = _rule(lambda last: "PASS" if last >= 100 else "INCONCLUSIVE")
    project = _daily_project(_edge_after(140, 100, 1.0), rule, registered_day=60)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("PASS", 140)
    assert _fresh_keys(project) == {(61, 140)}


def test_confirmed_pass_skips_looks_before_the_registration_day():
    days = (60, 80, 100, 120, 140, 160)
    project = _daily_project(_edge_after(160, 120, 1.0), _rule("PASS"), registered_day=120)
    out = _run(days, project)
    assert (out.outcome, out.decision_day) == ("PASS", 160)
    assert set(project.memo) == {(1, 120), (1, 140), (1, 160), (121, 160)}
    assert min(last for _, last in project.memo) >= 120


@pytest.mark.parametrize(("registered_day", "calls"), [(0, 3), (60, 4)])
def test_confirmed_pass_decision_day_is_the_confirming_look_not_the_last_listed_look(registered_day, calls):
    project = _daily_project(_edge_after(140, 60, 1.0), _rule("PASS"), registered_day=registered_day)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("PASS", 100) and out.decision_day != _LOOKS[-1]
    assert out.n_calls == calls == len(project.memo)


def test_confirmed_pass_is_open_on_an_invalid_whole_sample_verdict_and_keeps_it_in_the_memo():
    project = _daily_project(_edge_after(140, 60, 1.0), _rule(lambda last: "INVALID" if last == 80 else "PASS"))
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)
    assert project.memo[(1, 80)].verdict == "INVALID" and (1, 100) not in project.memo


def test_confirmed_pass_is_open_on_an_invalid_fresh_verdict_and_keeps_it_in_the_memo():
    project = _daily_project(_edge_after(140, 60, 1.0), _rule("PASS", fresh="INVALID"), registered_day=60)
    out = _run(_LOOKS, project)
    assert (out.outcome, out.decision_day) == ("OPEN", None)
    assert project.memo[(61, 100)].verdict == "INVALID" and (1, 120) not in project.memo


# ------------------------------------------------------------------ resolving and sealing the protocol procedure


def test_resolve_procedures_without_names_returns_only_baselines_and_names_resolve_confirmed_pass(spec):
    assert list(procs.resolve_procedures(spec, None)) == list(procs.baseline_procedures(spec))
    assert "confirmed_pass" not in procs.resolve_procedures(spec, None)
    assert list(procs.protocol_procedures(spec)) == ["confirmed_pass"]
    resolved = procs.resolve_procedures(spec, ["confirmed_pass", "single_look@60"])
    assert list(resolved) == ["confirmed_pass", "single_look@60"]


def test_confirmed_pass_resolved_from_a_spec_runs_on_the_spec_sequential_days(spec):
    short = dataclasses.replace(spec, sequential_days=_LOOKS)
    procedure = procs.resolve_procedures(short, ["confirmed_pass"])["confirmed_pass"]
    out = procs.run_procedure("confirmed_pass", procedure, _daily_project(_edge_after(140, 60, 1.0), _rule("PASS")))
    assert (out.outcome, out.decision_day) == ("PASS", 100)
    no_looks = dataclasses.replace(spec, sequential_days=())
    assert procs.protocol_procedures(no_looks) == {}
    with pytest.raises(SpecError):
        procs.resolve_procedures(no_looks, ["confirmed_pass"])


@dataclasses.dataclass
class _Judged:
    verdict: str


class _DuckView:
    """Only what the sealed contract describes: registered_day, judge(last_day, first_day=1), payload(...)."""

    def __init__(self, registered_day: int, daily, verdict_of) -> None:
        self.registered_day = registered_day
        self.horizon_days = len(daily)
        self._daily, self._verdict_of = daily, verdict_of
        self.judged: list[tuple[int, int]] = []

    def judge(self, last_day: int, first_day: int = 1) -> _Judged:
        self.judged.append((first_day, last_day))
        return _Judged(self._verdict_of(first_day, last_day))

    def payload(self, last_day: int, first_day: int = 1) -> dict:
        return {"daily_pnl": [{"pnl_pts": float(v)} for v in self._daily[first_day - 1 : last_day]]}


def test_sealed_look_days_are_every_twenty_days_from_sixty_and_the_horizon():
    assert procs.SEALED_LOOK_DAYS == (60, 80, 100, 120, 140, 160, 180, 200, 220, 240, 250)


def test_sealed_confirmed_pass_runs_on_a_duck_typed_view_with_nothing_registered():
    view = _DuckView(0, _edge_after(250, 60, 1.0), lambda first, last: "PASS")
    assert procs.sealed_procedure("confirmed_pass")(view) == "PASS"  # type: ignore[arg-type]
    assert view.judged == [(1, 60), (1, 80), (1, 100)]


def test_sealed_confirmed_pass_starts_at_the_registration_day_and_needs_the_fresh_window():
    view = _DuckView(120, _edge_after(250, 120, 1.0), lambda first, last: "PASS")
    assert procs.sealed_procedure("confirmed_pass")(view) == "PASS"  # type: ignore[arg-type]
    assert view.judged == [(1, 120), (1, 140), (1, 160), (121, 160)]
    stalled = _DuckView(120, _edge_after(250, 120, 1.0), lambda first, last: "PASS" if first == 1 else "INCONCLUSIVE")
    assert procs.sealed_procedure("confirmed_pass")(stalled) == "OPEN"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("verdict_of", "outcome", "looked"),
    [
        (lambda first, last: "PASS" if last == 80 else "INCONCLUSIVE", "PASS", [60, 80]),
        (lambda first, last: "KILL" if last == 100 else "INCONCLUSIVE", "KILL", [60, 80, 100]),
        (lambda first, last: "NEEDS-MORE-DAYS", "OPEN", list(procs.SEALED_LOOK_DAYS)),
    ],
)
def test_sealed_sequential_looks_stops_at_the_first_decision_on_the_sealed_days(verdict_of, outcome, looked):
    view = _DuckView(0, np.zeros(250), verdict_of)
    assert procs.sealed_procedure("sequential_looks")(view) == outcome  # type: ignore[arg-type]
    assert view.judged == [(1, day) for day in looked]


def test_sealed_procedure_refuses_an_unknown_name():
    with pytest.raises(SpecError, match="unknown sealed procedure"):
        procs.sealed_procedure("single_look@60")
