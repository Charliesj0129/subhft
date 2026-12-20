from __future__ import annotations

import json

import pytest

from hft_platform.alpha import sub_gate_audit as audit


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path, monkeypatch):
    path = tmp_path / "audit" / "sub_gate_runs.jsonl"
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_PATH", str(path))
    audit._reset_cache_for_tests()
    yield path
    audit._reset_cache_for_tests()


def _entry(name, **metrics):
    return {"name": name, "passed": True, "metrics": metrics}


_NUMERIC_EXTRACTORS = [
    (audit._extract_mean_net_edge, "edge_per_round_trip", "mean_net_edge_pts_per_trade"),
    (audit._extract_force_flat_share, "force_flat_residual", "force_flat_trip_share_pct"),
    (audit._extract_single_day_dominance, "single_day_dominance", "top_day_contribution_pct"),
    (audit._extract_drawdown_ratio, "monthly_distribution", "drawdown_to_avg_monthly_ratio"),
    (audit._extract_top_month_share, "monthly_distribution", "top_month_contribution_pct"),
    (audit._extract_worst_loss_share, "trade_concentration", "worst_loss_share_pct"),
    (audit._extract_replay_match_pct, "replay_parity", "match_pct"),
    (
        lambda advisory: audit._extract_monthly_metric(advisory, "median_monthly_net_pnl_pts"),
        "monthly_distribution",
        "median_monthly_net_pnl_pts",
    ),
    (
        lambda advisory: audit._extract_inventory_metric(advisory, "residual_mtm_pts"),
        "inventory_mtm",
        "residual_mtm_pts",
    ),
]
_IDS = [
    "edge",
    "force_flat",
    "single_day",
    "drawdown",
    "top_month",
    "worst_loss",
    "replay_match",
    "monthly_metric",
    "inventory_metric",
]


@pytest.mark.parametrize(("extract", "gate", "key"), _NUMERIC_EXTRACTORS, ids=_IDS)
def test_a_numeric_metric_is_lifted_as_a_float_from_the_named_gate(extract, gate, key):
    advisory = [_entry("other", **{key: 99}), _entry(gate, **{key: "3.5"})]

    assert extract(advisory) == 3.5
    assert isinstance(extract(advisory), float)


@pytest.mark.parametrize(("extract", "gate", "key"), _NUMERIC_EXTRACTORS, ids=_IDS)
def test_entries_that_are_not_mappings_are_skipped_while_searching(extract, gate, key):
    advisory = ["junk", None, 7, _entry(gate, **{key: 2})]

    assert extract(advisory) == 2.0


@pytest.mark.parametrize(("extract", "gate", "key"), _NUMERIC_EXTRACTORS, ids=_IDS)
@pytest.mark.parametrize(
    "advisory_factory",
    [
        lambda gate, key: None,
        lambda gate, key: [],
        lambda gate, key: [_entry("unrelated", **{key: 1})],
        lambda gate, key: [{"name": gate, "metrics": ["not", "a", "mapping"]}],
        lambda gate, key: [{"name": gate, "metrics": None}],
        lambda gate, key: [_entry(gate)],
        lambda gate, key: [_entry(gate, **{key: None})],
        lambda gate, key: [_entry(gate, **{key: "not-a-number"})],
        lambda gate, key: [_entry(gate, **{key: [1]})],
    ],
    ids=["none", "empty", "other_gate", "list_metrics", "null_metrics", "no_key", "null_value", "text", "list_value"],
)
def test_a_missing_or_unusable_metric_lifts_to_none(extract, gate, key, advisory_factory):
    assert extract(advisory_factory(gate, key)) is None


def test_the_first_matching_gate_decides_even_when_a_later_one_has_a_value():
    advisory = [_entry("edge_per_round_trip"), _entry("edge_per_round_trip", mean_net_edge_pts_per_trade=5)]

    assert audit._extract_mean_net_edge(advisory) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("fill_model", "fill_model"),
        ("never_seen_category", "unknown"),
        ("", None),
        (None, None),
        (5, None),
    ],
)
def test_the_replay_divergence_category_is_lifted_only_from_a_non_empty_string(value, expected):
    known = sorted(audit._DIVERGENCE_CATEGORIES)[0]
    value = known if value == "fill_model" else value
    expected = known if expected == "fill_model" else expected

    assert (
        audit._extract_replay_divergence_category([_entry("replay_parity", dominant_divergence_category=value)])
        == expected
    )


def test_the_divergence_category_search_skips_junk_and_rejects_non_mapping_metrics():
    known = sorted(audit._DIVERGENCE_CATEGORIES)[0]

    assert (
        audit._extract_replay_divergence_category(["junk", _entry("replay_parity", dominant_divergence_category=known)])
        == known
    )
    assert audit._extract_replay_divergence_category([{"name": "replay_parity", "metrics": "text"}]) is None
    assert audit._extract_replay_divergence_category(None) is None
    assert audit._extract_replay_divergence_category([_entry("other")]) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("adequate", "adequate"),
        ("needs_more_sample", "needs_more_sample"),
        ("complete", None),
        ("", None),
        (3, None),
    ],
)
def test_the_sample_adequacy_label_is_lifted_only_when_it_is_a_recognised_label(value, expected):
    advisory = ["junk", _entry("min_sample_size", sample_adequacy_label=value)]

    assert audit._extract_sample_adequacy_label(advisory) == expected


def test_the_sample_adequacy_search_rejects_non_mapping_metrics_and_missing_gates():
    assert audit._extract_sample_adequacy_label([{"name": "min_sample_size", "metrics": 5}]) is None
    assert audit._extract_sample_adequacy_label(None) is None
    assert audit._extract_sample_adequacy_label([_entry("other")]) is None


def test_normalising_sub_gates_drops_non_mappings_and_fills_defaults():
    rows = audit._normalize_sub_gates(["junk", {"name": "g", "passed": False, "metrics": None, "error": 1}])

    assert rows == [{"name": "g", "passed": False, "metrics": {}, "details": "", "error": True}]
    assert audit._normalize_sub_gates(None) == []


def _record(run_id="run-1", strategy_type="maker", **kwargs):
    return audit.record_sub_gate_run(
        run_id=run_id,
        strategy_name="s",
        instrument="TMFA6",
        strategy_type=strategy_type,
        profile_name="p",
        advisory=kwargs.pop("advisory", []),
        blocking=kwargs.pop("blocking", {"passed": True}),
        recorded_at_ns=1,
        **kwargs,
    )


def test_a_run_is_recorded_once_per_strategy_type(_isolated_ledger):
    assert _record() is True
    assert _record() is False
    assert _record(strategy_type="taker") is True

    rows = audit.read_runs()
    assert [(r["run_id"], r["strategy_type"]) for r in rows] == [("run-1", "maker"), ("run-1", "taker")]


def test_a_new_process_rebuilds_its_dedupe_set_from_valid_rows_only(_isolated_ledger):
    _isolated_ledger.parent.mkdir(parents=True)
    _isolated_ledger.write_text(
        "\n".join(
            [
                json.dumps({"run_id": "old", "strategy_type": "maker"}),
                "",
                "{broken json",
                json.dumps({"run_id": "", "strategy_type": "maker"}),
                json.dumps({"run_id": "no-type"}),
                json.dumps({"run_id": "other", "strategy_type": "taker"}),
            ]
        )
        + "\n"
    )

    assert _record(run_id="old") is False
    assert _record(run_id="other", strategy_type="taker") is False
    assert _record(run_id="no-type") is True
    assert _record(run_id="old", strategy_type="taker") is True


def test_a_warm_cache_is_reused_for_the_same_path_and_rebuilt_for_a_different_one(
    _isolated_ledger, tmp_path, monkeypatch
):
    assert _record() is True
    audit._CACHE.seen.add(("injected", "maker"))

    assert _record(run_id="injected") is False

    other = tmp_path / "other.jsonl"
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_PATH", str(other))
    assert _record(run_id="injected") is True
    assert audit._CACHE.warmed_for == other


def test_an_unreadable_ledger_is_treated_as_empty_and_logged(_isolated_ledger):
    _isolated_ledger.mkdir(parents=True)

    audit._CACHE.warm(_isolated_ledger)

    assert audit._CACHE.seen == set()
    assert audit._CACHE.warmed_for == _isolated_ledger


def test_a_failed_append_reports_false_and_leaves_the_run_unrecorded(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory")
    monkeypatch.setenv("HFT_SUB_GATE_AUDIT_PATH", str(blocker / "sub" / "runs.jsonl"))
    audit._reset_cache_for_tests()

    assert _record() is False
    assert audit._CACHE.contains("run-1", "maker") is False


def test_reading_skips_blank_and_corrupt_lines_and_filters_by_run(_isolated_ledger):
    _isolated_ledger.parent.mkdir(parents=True)
    _isolated_ledger.write_text(
        json.dumps({"run_id": "a", "n": 1}) + "\n\n{oops\n" + json.dumps({"run_id": "b", "n": 2}) + "\n"
    )

    assert [r["n"] for r in audit.read_runs()] == [1, 2]
    assert [r["n"] for r in audit.read_runs("b")] == [2]
    assert audit.read_runs("missing") == []


def test_reading_a_missing_ledger_gives_no_rows(_isolated_ledger):
    assert audit.read_runs() == []
