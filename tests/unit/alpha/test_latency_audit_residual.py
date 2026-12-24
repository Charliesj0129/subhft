"""Residual coverage for alpha.latency_audit: unresolved profiles, budgets, unreadable inputs and CLI plumbing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.alpha import latency_audit as la
from hft_platform.alpha.latency_audit import latency_audit

_REFERENCE = {
    "p95_v1": {
        "submit_ack_latency_ms": 36.0,
        "modify_ack_latency_ms": 43.0,
        "cancel_ack_latency_ms": 47.0,
    }
}


@pytest.mark.parametrize("profile", [None, [], "p95_v1", 7])
def test_unresolved_profile_fails_closed_under_strict(profile: Any) -> None:
    assert latency_audit(profile, strict=True) == {
        "passed": False,
        "reason": "latency_profile missing under strict profile",
    }


@pytest.mark.parametrize("profile", [None, [], "p95_v1", 7])
def test_unresolved_profile_is_advisory_pass_when_loose(profile: Any) -> None:
    assert latency_audit(profile, strict=False) == {
        "passed": True,
        "reason": "advisory: profile not resolved (loose mode)",
    }


@pytest.mark.parametrize(
    ("raw_id", "expected_id"),
    [("   ", None), ("", None), (None, None), ("  p95_v1  ", "p95_v1"), (12, "12")],
)
def test_profile_id_is_stripped_and_blank_ids_become_none(raw_id: Any, expected_id: str | None) -> None:
    profile = {"latency_profile_id": raw_id, "submit_ack_latency_ms": 30.0, "cancel_ack_latency_ms": 40.0}
    result = latency_audit(profile, strict=True)
    assert result["passed"] is True
    assert result["profile_id"] == expected_id


def test_cancel_budget_breach_fails_even_when_submit_is_inside_its_budget() -> None:
    profile = {"latency_profile_id": "p", "submit_ack_latency_ms": 50.0, "cancel_ack_latency_ms": 200.0}
    result = latency_audit(profile, strict=True, max_submit_ms=100.0, max_cancel_ms=100.0)
    assert result == {
        "passed": False,
        "reason": "cancel_ack_latency_ms=200.0 ms exceeds budget 100.0 ms",
        "profile_id": "p",
    }


def test_budgets_are_inclusive_and_skipped_when_unset() -> None:
    profile = {"latency_profile_id": "p", "submit_ack_latency_ms": 100.0, "cancel_ack_latency_ms": 100.0}
    assert latency_audit(profile, max_submit_ms=100.0, max_cancel_ms=100.0)["passed"] is True
    assert latency_audit(profile, max_submit_ms=None, max_cancel_ms=99.9)["passed"] is False
    assert latency_audit(profile, max_submit_ms=99.9, max_cancel_ms=None)["passed"] is False
    assert latency_audit(profile)["reason"] == "OK (submit_p95=100.0 ms, cancel_p95=100.0 ms)"


def test_malformed_profiles_yaml_gives_no_reference_profiles_and_logs_a_warning(tmp_path: Path) -> None:
    config_dir = tmp_path / "config" / "research"
    config_dir.mkdir(parents=True)
    (config_dir / "latency_profiles.yaml").write_text("profiles: [unclosed\n  - : :\n", encoding="utf-8")
    with capture_logs() as logs:
        assert la._load_latency_profiles(tmp_path) == {}
    (event,) = [e for e in logs if e["event"] == "failed to load latency_profiles.yaml"]
    assert event["log_level"] == "warning"
    assert event["path"] == str(config_dir / "latency_profiles.yaml")


def test_profiles_yaml_without_a_profiles_key_gives_no_reference_profiles(tmp_path: Path) -> None:
    config_dir = tmp_path / "config" / "research"
    config_dir.mkdir(parents=True)
    (config_dir / "latency_profiles.yaml").write_text("", encoding="utf-8")
    assert la._load_latency_profiles(tmp_path) == {}


@pytest.mark.parametrize("body", ["{not json", "[1, 2]", '{"alpha_id": ""}', '{"other": 1}', "null"])
def test_alpha_id_falls_back_to_the_directory_when_the_scorecard_names_none(tmp_path: Path, body: str) -> None:
    scorecard = (
        tmp_path / "research" / "experiments" / "validations" / "my_alpha" / "20260318T000000Z" / "scorecard.json"
    )
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text(body, encoding="utf-8")
    assert la._alpha_id_from_path(scorecard, tmp_path) == "my_alpha"


def test_alpha_id_of_a_scorecard_directly_under_experiments_is_its_parent_directory(tmp_path: Path) -> None:
    scorecard = tmp_path / "research" / "experiments" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text("{}", encoding="utf-8")
    assert la._alpha_id_from_path(scorecard, tmp_path) == "experiments"


def test_alpha_id_of_a_scorecard_outside_the_experiments_tree_is_its_parent_directory(tmp_path: Path) -> None:
    scorecard = tmp_path / "elsewhere" / "stray_alpha" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text("{}", encoding="utf-8")
    assert la._alpha_id_from_path(scorecard, tmp_path / "root") == "stray_alpha"


def test_alpha_id_prefers_the_scorecards_own_field(tmp_path: Path) -> None:
    scorecard = tmp_path / "research" / "experiments" / "validations" / "dir_name" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text(json.dumps({"alpha_id": "declared"}), encoding="utf-8")
    assert la._alpha_id_from_path(scorecard, tmp_path) == "declared"


@pytest.mark.parametrize("profile_id", [None, "", 0])
def test_validate_profile_without_an_id_is_invalid_and_stops(profile_id: Any) -> None:
    valid, issues = la._validate_profile({"latency_profile_id": profile_id}, _REFERENCE)
    assert valid is False
    assert issues == ["latency_profile.latency_profile_id is missing"]


def test_validate_profile_skips_fields_the_reference_does_not_declare() -> None:
    reference = {"p": {"submit_ack_latency_ms": 36.0}}
    profile = {"latency_profile_id": "p", "submit_ack_latency_ms": 36.0, "cancel_ack_latency_ms": 1.0}
    assert la._validate_profile(profile, reference) == (True, [])


def test_validate_profile_reports_a_field_the_scorecard_omits() -> None:
    profile = {"latency_profile_id": "p95_v1", "submit_ack_latency_ms": 36.0, "modify_ack_latency_ms": 43.0}
    valid, issues = la._validate_profile(profile, _REFERENCE)
    assert valid is False
    assert issues == ["latency_profile.cancel_ack_latency_ms is missing (reference=47.0)"]


@pytest.mark.parametrize("bad_value", ["fast", [1], {"ms": 1}])
def test_validate_profile_reports_a_non_numeric_field_and_keeps_checking_the_rest(bad_value: Any) -> None:
    profile = {
        "latency_profile_id": "p95_v1",
        "submit_ack_latency_ms": bad_value,
        "modify_ack_latency_ms": 10.0,
        "cancel_ack_latency_ms": 47.0,
    }
    valid, issues = la._validate_profile(profile, _REFERENCE)
    assert valid is False
    assert issues[0] == f"latency_profile.submit_ack_latency_ms is non-numeric: {bad_value!r}"
    assert len(issues) == 2
    assert issues[1].startswith("latency_profile.modify_ack_latency_ms=10.0 < reference*0.8=34.400")


def test_validate_profile_accepts_a_value_exactly_at_the_tolerance_floor() -> None:
    profile = {
        "latency_profile_id": "p95_v1",
        "submit_ack_latency_ms": 36.0 * 0.8,
        "modify_ack_latency_ms": 43.0,
        "cancel_ack_latency_ms": 47.0,
    }
    assert la._validate_profile(profile, _REFERENCE) == (True, [])


@pytest.mark.parametrize(
    ("stress_test", "issue"),
    [
        ("passed", "stress_test has unexpected type: str"),
        ([True], "stress_test has unexpected type: list"),
        (1, "stress_test has unexpected type: int"),
    ],
)
def test_scorecard_with_a_mistyped_stress_test_is_not_stress_tested_and_says_why(
    tmp_path: Path, stress_test: Any, issue: str
) -> None:
    scorecard = tmp_path / "research" / "experiments" / "promotions" / "a" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text(
        json.dumps(
            {
                "alpha_id": "a",
                "latency_profile": {"latency_profile_id": "p95_v1", **_REFERENCE["p95_v1"]},
                "stress_test": stress_test,
            }
        ),
        encoding="utf-8",
    )
    result = la._audit_scorecard(scorecard, _REFERENCE, tmp_path)
    assert result.stress_tested is False
    assert result.profile_valid is True
    assert result.issues == (issue,)


def test_scorecard_without_a_stress_test_records_it_without_an_issue(tmp_path: Path) -> None:
    scorecard = tmp_path / "research" / "experiments" / "promotions" / "a" / "scorecard.json"
    scorecard.parent.mkdir(parents=True)
    scorecard.write_text(
        json.dumps({"alpha_id": "a", "latency_profile": {"latency_profile_id": "p95_v1", **_REFERENCE["p95_v1"]}}),
        encoding="utf-8",
    )
    result = la._audit_scorecard(scorecard, _REFERENCE, tmp_path)
    assert (result.stress_tested, result.issues) == (False, ())


def test_arg_parser_defaults_and_flags(tmp_path: Path) -> None:
    parser = la._build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.project_root is None
    assert defaults.strict is False
    parsed = parser.parse_args(["--project-root", str(tmp_path), "--strict"])
    assert parsed.project_root == tmp_path
    assert parsed.strict is True


def test_detected_project_root_is_the_checkout_that_holds_this_package() -> None:
    root = la._detect_project_root()
    assert root == Path(la.__file__).resolve().parents[3]
    assert (root / "src" / "hft_platform" / "alpha" / "latency_audit.py").is_file()
