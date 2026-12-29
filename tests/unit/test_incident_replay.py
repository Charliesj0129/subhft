"""Incident inventory and replay harness.

The replay tests run every scenario on the parent of its fix commit, on the fix commit and
on the current tree. They are skipped when the clone is too shallow to resolve the commits.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from scripts.roadmap import incident_replay as ir

INVENTORY = ir.load_inventory()
REPLAY_RECORDS = [r for r in INVENTORY["incidents"] if r["reconstruction"]["status"] == "replay"]
CHEAP_RECORD = next(r for r in REPLAY_RECORDS if r["id"].endswith("night-session-tail-outside-reconnect-window"))
CREDENTIAL_KEYS = re.compile(r"(?i)(password|secret|api_?key|token_?value|person_?id|account|cert|passwd)")
MAX_FIXTURE_BYTES = 20_000


def record_of(status="replay"):
    return copy.deepcopy(next(r for r in INVENTORY["incidents"] if r["reconstruction"]["status"] == status))


def inventory_with(*records):
    return {"incidents": list(records)}


def ground_truth():
    return {
        "incident": {"chain": ["a", "b"], "end_state": {"x": 1}},
        "fixed": {"absent_steps": ["b"], "end_state": {"x": 0}},
    }


def observation(chain, end_state, tree_src="", modules=("hft_platform.core",), outside=()):
    return {
        "chain": chain,
        "end_state": end_state,
        "provenance": {"tree_src": tree_src, "modules_imported": list(modules), "modules_outside_tree": list(outside)},
    }


class TestInventory:
    def test_inventory_is_structurally_sound(self):
        assert ir.validate_inventory(INVENTORY) == []

    def test_every_record_stays_in_the_denominator(self):
        outcomes = [
            ir.unreconstructed_outcome(r)
            if r["reconstruction"]["status"] != "replay"
            else ir.Outcome(r["id"], "scenario_error")
            for r in INVENTORY["incidents"]
        ]
        summary = ir.summarize(INVENTORY, outcomes)
        assert summary["records"] == len(INVENTORY["incidents"])
        assert summary["reconstructed"] == 0
        assert summary["rate_over_records"] == 0.0
        assert summary["unreviewed_fix_commits"] == len(INVENTORY["unreviewed_fix_commits"])

    def test_unreconstructed_records_carry_a_reason_and_the_evidence_state(self):
        for record in INVENTORY["incidents"]:
            if record["reconstruction"]["status"] == "not_reconstructed":
                assert record["reconstruction"]["reason"] in ir.REASONS, record["id"]
                assert record["evidence"]["retained"] in ir.RETAINED, record["id"]

    def test_gone_evidence_is_never_marked_replayable(self):
        for record in REPLAY_RECORDS:
            assert record["evidence"]["retained"] != "no", record["id"]
        gone = [r for r in INVENTORY["incidents"] if r["reconstruction"].get("reason") == "evidence_gone"]
        assert gone
        assert all(r["reconstruction"]["status"] == "not_reconstructed" for r in gone)

    def test_replays_with_inferred_inputs_are_declared(self):
        inferred = {r["id"] for r in REPLAY_RECORDS if r["evidence"]["inputs"] == "inferred"}
        assert inferred == {
            "INC-20260427-tmfe6-missing-from-symbols-price-cap",
            "INC-20260725-quote-facade-stranded",
            "INC-20260810-order-event-dict-not-serializable",
            "INC-20260823-unbound-family-read-as-wildcard",
            "INC-20260828-restart-turned-realized-pnl-into-drawdown",
            "INC-20260907-pending-slot-freeze-breaker-open",
            "INC-20260908-exported-drawdown-gauge-diverged",
            "INC-20260908-storm-pinned-by-frozen-drawdown",
            "INC-20261015-carried-long-relatches-daily-stop",
        }

    def test_the_population_covers_every_incident_report_in_the_repository(self):
        text = json.dumps(INVENTORY["incidents"])
        for report in sorted(Path(ir.REPO, "docs", "incidents").glob("2*.md")):
            assert report.name in text, report.name

    def test_fixtures_hold_no_credentials_and_no_bulk_data(self):
        def keys(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    yield str(key)
                    yield from keys(value)
            elif isinstance(node, list):
                for value in node:
                    yield from keys(value)

        files = [p for p in ir.FIXTURES.rglob("*") if p.is_file()]
        assert files
        for path in files:
            assert path.stat().st_size < MAX_FIXTURE_BYTES, path
            if path.suffix == ".json":
                found = [k for k in keys(json.loads(path.read_text())) if CREDENTIAL_KEYS.search(k)]
                assert not found, (path, found)

    def test_private_notes_are_cited_by_one_generic_source_and_never_by_file_name(self):
        sources = [s for r in INVENTORY["incidents"] for s in r["evidence"]["sources"]]
        notes = [s for s in sources if s["kind"] in {"memory", "private_note"}]
        assert notes
        assert {(s["kind"], s["ref"]) for s in notes} == {("private_note", "private operator note")}
        bare_names = [s["ref"] for s in sources if s["kind"] != "commit" and re.fullmatch(r"[a-z0-9_]+", str(s["ref"]))]
        assert bare_names == []
        assert not [p for p in INVENTORY["population_sources"] if "memory" in str(p["source"]).lower()]

    def test_the_loss_stop_fixtures_take_their_limits_from_the_public_source_defaults(self):
        from hft_platform.config.schema import IntraDayPnlConfig

        defaults = IntraDayPnlConfig()
        names = ("2026-08-26-daily-loss-stop-never-clears", "2026-09-11-peak-drawdown-double-counted-fill")
        for name in names:
            text = (ir.FIXTURES / name / "inputs.json").read_text()
            assert "config/env/prod" not in text, name
            limits = json.loads(text)["limits"]["intraday_pnl"]
            for key in ("soft_limit_ntd", "hard_limit_ntd", "soft_recovery_ntd", "soft_limit_cooldown_s"):
                assert limits[key] == getattr(defaults, key), (name, key)


class TestValidation:
    def test_duplicate_ids_are_rejected(self):
        record = record_of("not_reconstructed")
        assert any("duplicate id" in p for p in ir.validate_inventory(inventory_with(record, copy.deepcopy(record))))

    def test_not_reconstructed_needs_a_reason(self):
        record = record_of("not_reconstructed")
        del record["reconstruction"]["reason"]
        assert any("needs a reason" in p for p in ir.validate_inventory(inventory_with(record)))

    def test_replay_needs_ground_truth_written_from_the_record(self):
        record = record_of()
        del record["ground_truth"]
        problems = ir.validate_inventory(inventory_with(record))
        assert any("ground_truth.incident" in p for p in problems)
        assert any("ground_truth.basis" in p for p in problems)

    def test_replay_of_gone_evidence_is_rejected(self):
        record = record_of()
        record["evidence"]["retained"] = "no"
        assert any("retained is no" in p for p in ir.validate_inventory(inventory_with(record)))

    def test_replay_must_classify_its_inputs(self):
        record = record_of()
        record["evidence"]["inputs"] = "guessed"
        assert any("evidence.inputs" in p for p in ir.validate_inventory(inventory_with(record)))

    def test_replay_scenario_and_fixture_must_exist(self):
        record = record_of()
        record["reconstruction"]["scenario"] = "no_such_scenario"
        record["reconstruction"]["fixture"] = "no-such-fixture"
        problems = ir.validate_inventory(inventory_with(record))
        assert any("has no file" in p for p in problems)
        assert any("is not a directory" in p for p in problems)

    def test_a_record_with_a_scenario_cannot_claim_not_reconstructed(self):
        record = record_of("not_reconstructed")
        record["reconstruction"]["scenario"] = CHEAP_RECORD["reconstruction"]["scenario"]
        assert any("must use status replay" in p for p in ir.validate_inventory(inventory_with(record)))

    def test_an_empty_inventory_is_rejected(self):
        assert ir.validate_inventory({"incidents": []})


class TestReplayRequirements:
    def test_a_missing_tool_keeps_the_record_out_of_the_reconstructed_count(self, tmp_path):
        record = record_of()
        record["reconstruction"]["requires"] = ["no-such-incident-tool"]
        outcome = ir.replay(record, tmp_path / "trees", tmp_path / "run")
        assert outcome.result in {"tool_unavailable", "pre_fix_tree_unavailable"}
        assert not outcome.reconstructed

    @pytest.mark.parametrize(
        "path", ["/etc/passwd.txt", "../outside.yaml", "config/settings.py", "deploy/.env.prod", "config"]
    )
    def test_extra_tree_paths_cannot_leave_the_repository_or_name_secrets(self, path):
        record = record_of()
        record["reconstruction"]["tree_paths"] = [path]
        assert any("tree_paths" in p for p in ir.validate_inventory(inventory_with(record)))

    @pytest.mark.parametrize("limit", [0, ir.MAX_SCENARIO_TIMEOUT_S + 1, "900"])
    def test_a_scenario_timeout_is_bounded(self, limit):
        record = record_of()
        record["reconstruction"]["timeout_s"] = limit
        assert any("timeout_s" in p for p in ir.validate_inventory(inventory_with(record)))


class TestComparison:
    def test_incident_side_accepts_the_recorded_chain_and_end_state(self):
        truth = ground_truth()["incident"]
        assert ir.compare_incident_side(truth, observation(["a", "b"], {"x": 1})) == []

    def test_incident_side_rejects_a_missing_step_and_a_different_end_state(self):
        truth = ground_truth()["incident"]
        assert ir.compare_incident_side(truth, observation(["a"], {"x": 1}))
        assert ir.compare_incident_side(truth, observation(["a", "b"], {"x": 2}))

    def test_fixed_side_rejects_a_step_that_should_be_absent(self):
        truth = ground_truth()["fixed"]
        assert ir.compare_fixed_side(truth, observation(["a"], {"x": 0})) == []
        assert any("still occur" in m for m in ir.compare_fixed_side(truth, observation(["a", "b"], {"x": 0})))

    def test_fixed_side_rejects_a_different_end_state(self):
        truth = ground_truth()["fixed"]
        assert ir.compare_fixed_side(truth, observation(["a"], {"x": 1}))

    def test_provenance_rejects_a_foreign_tree_and_borrowed_modules(self, tmp_path):
        good = observation([], {}, tree_src=str(tmp_path))
        assert ir.provenance_problems(good, tmp_path) == []
        assert ir.provenance_problems(observation([], {}, tree_src=str(tmp_path / "other")), tmp_path)
        assert ir.provenance_problems(observation([], {}, tree_src=str(tmp_path), outside=["hft_platform.x"]), tmp_path)
        assert ir.provenance_problems(observation([], {}, tree_src=str(tmp_path), modules=()), tmp_path)


class TestSummary:
    def outcomes(self):
        return [
            ir.Outcome("a", "reconstructed"),
            ir.Outcome("b", ir.INFERRED_RESULT),
            ir.Outcome("c", "not_reconstructed", "evidence_gone"),
            ir.Outcome("d", "incident_not_reproduced"),
        ]

    def test_inferred_inputs_are_not_counted_as_reconstructed(self):
        summary = ir.summarize({"incidents": [], "unreviewed_fix_commits": []}, self.outcomes())
        assert summary["records"] == 4
        assert summary["reconstructed"] == 1
        assert summary["reproduced_with_inferred_inputs"] == 1
        assert summary["rate_over_records"] == 0.25

    def test_unreviewed_commits_widen_the_denominator(self):
        inventory = {"incidents": [], "unreviewed_fix_commits": [{"commit": "abc"}] * 4}
        summary = ir.summarize(inventory, self.outcomes())
        assert summary["rate_including_unreviewed"] == round(1 / 8, 4)

    def test_unreconstructed_reasons_are_counted_separately(self):
        summary = ir.summarize({"incidents": []}, self.outcomes())
        assert summary["by_result"]["not_reconstructed:evidence_gone"] == 1

    def test_a_partial_run_is_labelled(self):
        summary = ir.summarize({"incidents": []}, self.outcomes()[:1])
        summary["partial_run"] = "a"
        assert "PARTIAL RUN" in ir.format_report(summary, self.outcomes()[:1])

    def test_covered_commits_cover_every_cited_commit(self):
        covered = ir.covered_commits(INVENTORY)
        for record in INVENTORY["incidents"]:
            fix = record["reconstruction"].get("fix_commit") or record["reconstruction"].get("candidate_fix_commit")
            if fix:
                assert fix[:9] in covered

    def test_unreviewed_list_excludes_commits_a_record_cites(self):
        listed = {item["commit"][:9] for item in INVENTORY["unreviewed_fix_commits"]}
        cited = {
            str(source["ref"])[:9]
            for record in INVENTORY["incidents"]
            for source in record["evidence"]["sources"]
            if source["kind"] == "commit"
        }
        assert not listed & cited


def shallow_clone_for(record):
    fix = record["reconstruction"]["fix_commit"]
    return ir.resolve_commit(fix) is None or ir.resolve_commit(f"{fix}^") is None


@pytest.fixture(scope="module")
def trees(tmp_path_factory):
    return tmp_path_factory.mktemp("incident-trees")


class TestTreeIsolation:
    def test_a_tree_without_the_platform_does_not_borrow_the_working_tree(self, tmp_path):
        empty = tmp_path / "src"
        empty.mkdir()
        scenario = CHEAP_RECORD["reconstruction"]
        with pytest.raises(RuntimeError):
            ir.run_scenario(scenario["scenario"], empty, scenario["fixture"], tmp_path / "run")


def replay_param(record):
    """One replay case; a record with its own scenario limit gets a test timeout covering its three trees."""
    limit = record["reconstruction"].get("timeout_s")
    marks = [pytest.mark.timeout(3 * limit if limit else 240)]
    return pytest.param(record, id=record["id"], marks=marks)


@pytest.mark.parametrize("record", [replay_param(r) for r in REPLAY_RECORDS])
class TestReplay:
    def test_incident_reproduces_on_the_pre_fix_tree_and_is_absent_with_the_fix(self, record, trees, tmp_path):
        if shallow_clone_for(record):
            pytest.skip("fix commit or its parent is not in this clone")
        missing = ir.missing_tools(record["reconstruction"].get("requires") or [])
        if missing:
            pytest.skip(f"local tools not available: {missing}")
        outcome = ir.replay(record, trees, tmp_path / "run")
        assert outcome.mismatches == []
        assert outcome.result in {"reconstructed", ir.INFERRED_RESULT}
        truth = record["ground_truth"]
        assert ir.compare_fixed_side(truth["fixed"], outcome.pre_fix), "the pre-fix tree must not look fixed"
        assert ir.compare_incident_side(truth["incident"], outcome.fixed), "the current tree must not show the incident"


@pytest.mark.timeout(240)
class TestReplayIsNotVacuous:
    def test_wrong_incident_ground_truth_is_reported_as_not_reproduced(self, trees, tmp_path):
        if shallow_clone_for(CHEAP_RECORD):
            pytest.skip("fix commit or its parent is not in this clone")
        record = copy.deepcopy(CHEAP_RECORD)
        record["ground_truth"]["incident"]["end_state"]["within_window"]["Sat 02:30"] = True
        assert ir.replay(record, trees, tmp_path / "run").result == "incident_not_reproduced"

    def test_wrong_fixed_ground_truth_is_reported_as_fix_not_effective(self, trees, tmp_path):
        if shallow_clone_for(CHEAP_RECORD):
            pytest.skip("fix commit or its parent is not in this clone")
        record = copy.deepcopy(CHEAP_RECORD)
        record["ground_truth"]["fixed"]["end_state"]["within_window"]["Sat 02:30"] = False
        assert ir.replay(record, trees, tmp_path / "run").result == "fix_not_effective"

    def test_an_unresolvable_fix_commit_is_not_counted(self, trees, tmp_path):
        record = copy.deepcopy(CHEAP_RECORD)
        record["reconstruction"]["fix_commit"] = "0" * 40
        outcome = ir.replay(record, trees, tmp_path / "run")
        assert outcome.result == "pre_fix_tree_unavailable"
        assert not outcome.reconstructed
