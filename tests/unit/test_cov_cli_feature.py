"""Coverage tests for hft_platform.cli._feature: profiles, rollout, validate and preflight commands."""

from __future__ import annotations

import json
from argparse import Namespace
from types import SimpleNamespace

import pytest

from hft_platform.cli import _feature
from hft_platform.feature.rollout import FeatureRolloutController
from hft_platform.strategy.compat import StrategyFeatureCompatibilityIssue

FEATURE_SET = "lob_shared_v3"


@pytest.fixture(autouse=True)
def _clean_feature_env(monkeypatch):
    monkeypatch.delenv("HFT_FEATURE_PROFILE_ID", raising=False)
    monkeypatch.delenv("HFT_FEATURE_PROFILES_CONFIG", raising=False)
    monkeypatch.delenv("HFT_FEATURE_ROLLOUT_STATE_PATH", raising=False)


def _profiles_file(tmp_path, body: str):
    path = tmp_path / "feature_profiles.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def _two_profiles(tmp_path):
    return _profiles_file(
        tmp_path,
        "default_profile_id: p1\n"
        "profiles:\n"
        f"  - profile_id: p1\n    feature_set_id: {FEATURE_SET}\n    state: active\n    params: {{ema_window: 4}}\n"
        f"  - profile_id: p2\n    feature_set_id: {FEATURE_SET}\n    state: shadow\n"
        "  - profile_id: px\n    feature_set_id: other_set\n    state: active\n",
    )


def _out(capsys):
    return json.loads(capsys.readouterr().out)


class TestProfiles:
    def test_json_output_dumps_the_registry(self, tmp_path, capsys):
        path = _two_profiles(tmp_path)

        _feature.cmd_feature_profiles(Namespace(path=str(path), json=True))

        payload = _out(capsys)
        assert payload["path"] == str(path)
        assert payload["default_profile_id"] == "p1"
        assert [p["profile_id"] for p in payload["profiles"]] == ["p1", "p2", "px"]
        assert payload["errors"] == []

    def test_text_output_lists_each_profile(self, tmp_path, capsys):
        path = _two_profiles(tmp_path)

        _feature.cmd_feature_profiles(Namespace(path=str(path), json=False))

        assert capsys.readouterr().out == (
            f"Feature profiles path: {path}\n"
            "Default profile: p1\n"
            f"- p1 set={FEATURE_SET} state=active enabled=True params={{'ema_window': 4}}\n"
            f"- p2 set={FEATURE_SET} state=shadow enabled=True params={{}}\n"
            "- px set=other_set state=active enabled=True params={}\n"
        )

    def test_text_output_reports_validation_errors(self, tmp_path, capsys):
        path = _profiles_file(
            tmp_path,
            f"default_profile_id: ghost\nprofiles:\n  - profile_id: p1\n    feature_set_id: {FEATURE_SET}\n",
        )

        _feature.cmd_feature_profiles(Namespace(path=str(path)))

        out = capsys.readouterr().out
        assert out.endswith("Validation errors:\n  - default profile 'ghost' not found\n")

    def test_text_output_for_an_absent_file_has_no_profiles(self, tmp_path, capsys):
        path = tmp_path / "missing.yaml"

        _feature.cmd_feature_profiles(Namespace(path=str(path)))

        assert capsys.readouterr().out == f"Feature profiles path: {path}\nDefault profile: None\n"


class TestRolloutStatus:
    def _state(self, tmp_path):
        state_path = tmp_path / "state.json"
        controller = FeatureRolloutController.from_file(state_path)
        controller.set_assignment(feature_set_id=FEATURE_SET, state="active", profile_id="p1")
        controller.set_assignment(feature_set_id="other_set", state="active", profile_id="gone")
        return state_path

    def test_filter_skips_other_feature_sets(self, tmp_path, capsys):
        profiles = _two_profiles(tmp_path)
        state_path = self._state(tmp_path)

        _feature.cmd_feature_rollout_status(
            Namespace(profiles=str(profiles), state_path=str(state_path), feature_set="other_set")
        )

        payload = _out(capsys)
        assert [s["feature_set_id"] for s in payload["sets"]] == ["other_set"]
        assert payload["sets"][0]["resolved_profile_id"] == "gone"
        assert payload["sets"][0]["resolved_profile_exists"] is False
        assert payload["feature_profiles_path"] == str(profiles)
        assert payload["rollout_state_path"] == str(state_path)

    def test_filter_without_an_assignment_adds_a_placeholder_entry(self, tmp_path, capsys):
        profiles = _two_profiles(tmp_path)
        state_path = self._state(tmp_path)

        _feature.cmd_feature_rollout_status(
            Namespace(profiles=str(profiles), state_path=str(state_path), feature_set="ghost_set")
        )

        assert _out(capsys)["sets"] == [
            {
                "feature_set_id": "ghost_set",
                "state": None,
                "resolved_profile_id": None,
                "resolved_profile_exists": False,
                "note": "no rollout assignment yet",
            }
        ]


class TestRolloutSet:
    def _args(self, tmp_path, **overrides):
        values = {
            "profiles": str(_two_profiles(tmp_path)),
            "state_path": str(tmp_path / "state.json"),
            "feature_set": FEATURE_SET,
            "state": "active",
            "profile_id": "p1",
            "actor": "tester",
            "notes": "n",
        }
        values.update(overrides)
        return Namespace(**values)

    def test_unknown_profile_is_refused_and_nothing_is_saved(self, tmp_path, capsys):
        args = self._args(tmp_path, profile_id="nope")

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_rollout_set(args)

        assert exc.value.code == 1
        payload = _out(capsys)
        assert payload["ok"] is False
        assert payload["error"].startswith("unknown profile_id 'nope': ")
        assert not (tmp_path / "state.json").exists()

    def test_profile_for_another_feature_set_is_refused(self, tmp_path, capsys):
        args = self._args(tmp_path, profile_id="px")

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_rollout_set(args)

        assert exc.value.code == 1
        assert _out(capsys) == {
            "ok": False,
            "error": f"profile 'px' targets feature_set 'other_set', not '{FEATURE_SET}'",
        }
        assert not (tmp_path / "state.json").exists()

    def test_invalid_state_is_reported_with_the_state_path(self, tmp_path, capsys):
        args = self._args(tmp_path, state="bogus")

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_rollout_set(args)

        assert exc.value.code == 1
        assert _out(capsys) == {
            "ok": False,
            "error": "Invalid rollout state: bogus",
            "path": str(tmp_path / "state.json"),
        }

    def test_disabling_without_a_profile_skips_profile_validation(self, tmp_path, capsys):
        args = self._args(tmp_path, state="disabled", profile_id=None)

        _feature.cmd_feature_rollout_set(args)

        payload = _out(capsys)
        assert payload["ok"] is True
        assert payload["assignment"]["state"] == "disabled"
        assert payload["assignment"]["actor"] == "tester"
        saved = json.loads((tmp_path / "state.json").read_text())
        assert [s["feature_set_id"] for s in saved["sets"]] == [FEATURE_SET]


class TestRolloutRollback:
    def test_rollback_without_an_assignment_reports_the_error(self, tmp_path, capsys):
        state_path = tmp_path / "state.json"

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_rollout_rollback(
                Namespace(state_path=str(state_path), feature_set="ghost_set", actor="t", notes="")
            )

        assert exc.value.code == 1
        payload = _out(capsys)
        assert payload["ok"] is False
        assert "No rollout assignment for feature_set 'ghost_set'" in payload["error"]
        assert payload["path"] == str(state_path)

    def test_rollback_without_a_previous_profile_reports_the_error(self, tmp_path, capsys):
        state_path = tmp_path / "state.json"
        FeatureRolloutController.from_file(state_path).set_assignment(
            feature_set_id=FEATURE_SET, state="active", profile_id="p1"
        )

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_rollout_rollback(
                Namespace(state_path=str(state_path), feature_set=FEATURE_SET, actor="t", notes="")
            )

        assert exc.value.code == 1
        assert "No previous active profile recorded" in _out(capsys)["error"]


class TestValidate:
    def test_without_any_profile_the_engine_alone_is_valid(self, tmp_path, capsys):
        _feature.cmd_feature_validate(Namespace(path=str(tmp_path / "missing.yaml")))

        payload = _out(capsys)
        assert payload == {
            "ok": True,
            "feature_set_id": FEATURE_SET,
            "schema_version": 3,
            "active_profile_id": None,
            "errors": [],
        }

    def test_an_active_profile_is_applied_and_reported(self, tmp_path, capsys):
        path = _two_profiles(tmp_path)

        _feature.cmd_feature_validate(Namespace(path=str(path)))

        payload = _out(capsys)
        assert payload["ok"] is True
        assert payload["active_profile_id"] == "p1"

    def test_a_profile_with_an_invalid_window_fails_validation(self, tmp_path, capsys):
        path = _profiles_file(
            tmp_path,
            f"profiles:\n  - profile_id: bad\n    feature_set_id: {FEATURE_SET}\n    params: {{ema_window: 0}}\n",
        )

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_validate(Namespace(path=str(path)))

        assert exc.value.code == 1
        payload = _out(capsys)
        assert payload["ok"] is False
        assert payload["errors"] == ["ema_window must be > 0"]

    def test_a_profile_the_engine_cannot_apply_is_reported(self, tmp_path, capsys):
        path = _profiles_file(
            tmp_path,
            f"profiles:\n  - profile_id: future\n    feature_set_id: {FEATURE_SET}\n    schema_version: 99\n",
        )

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_validate(Namespace(path=str(path)))

        assert exc.value.code == 1
        payload = _out(capsys)
        assert payload["ok"] is False
        assert payload["active_profile_id"] is None
        assert payload["errors"][0] == "profile schema_version=99 > runtime schema_version=3"
        assert payload["errors"][1].startswith("Failed to apply active profile 'future': ")


class TestPreflight:
    @pytest.fixture()
    def strategies(self, monkeypatch):
        seen: dict[str, object] = {}
        issues: list = []

        class FakeRegistry:
            def __init__(self, path) -> None:
                seen["path"] = path

            def instantiate(self):
                return [object(), object()]

        def fake_check(strategy_list, engine):
            seen["checked"] = (len(strategy_list), engine.feature_set_id())
            return issues

        monkeypatch.setattr("hft_platform.strategy.registry.StrategyRegistry", FakeRegistry)
        monkeypatch.setattr("hft_platform.strategy.compat.check_strategies_feature_compat", fake_check)
        return SimpleNamespace(seen=seen, issues=issues)

    def test_clean_preflight_applies_the_active_profile(self, tmp_path, strategies, capsys):
        path = _two_profiles(tmp_path)

        _feature.cmd_feature_preflight(Namespace(profiles=str(path), strategies="strategies.yaml"))

        payload = _out(capsys)
        assert payload == {
            "feature_set_id": FEATURE_SET,
            "feature_schema_version": 3,
            "feature_profile_id": "p1",
            "strategy_count": 2,
            "issues": [],
            "ok": True,
        }
        assert strategies.seen == {"path": "strategies.yaml", "checked": (2, FEATURE_SET)}

    def test_preflight_without_profiles_reports_no_profile(self, tmp_path, strategies, capsys):
        _feature.cmd_feature_preflight(Namespace(profiles=str(tmp_path / "missing.yaml")))

        payload = _out(capsys)
        assert payload["feature_profile_id"] is None
        assert payload["ok"] is True
        assert strategies.seen["path"] == "config/live/strategies.yaml"

    def test_warnings_do_not_fail_the_preflight(self, tmp_path, strategies, capsys):
        strategies.issues.append(StrategyFeatureCompatibilityIssue("s1", "warning", "w", "just a warning"))

        _feature.cmd_feature_preflight(Namespace(profiles=str(tmp_path / "missing.yaml")))

        payload = _out(capsys)
        assert payload["ok"] is True
        assert payload["issues"][0]["level"] == "warning"

    def test_an_error_issue_fails_the_preflight(self, tmp_path, strategies, capsys):
        strategies.issues.append(StrategyFeatureCompatibilityIssue("s1", "error", "missing_feature", "no such feature"))

        with pytest.raises(SystemExit) as exc:
            _feature.cmd_feature_preflight(Namespace(profiles=str(tmp_path / "missing.yaml")))

        assert exc.value.code == 1
        payload = _out(capsys)
        assert payload["ok"] is False
        assert payload["issues"] == [
            {"strategy_id": "s1", "level": "error", "code": "missing_feature", "message": "no such feature"}
        ]
