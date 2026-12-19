from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hft_platform.alpha import audit as audit_module
from hft_platform.alpha import canary, shadow_parity
from hft_platform.alpha.canary import CanaryMonitor, CanaryStatus


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("2.5", 2.5), (3, 3.0), ("abc", None), ([1], None)],
)
def test_a_value_is_read_as_a_float_or_not_at_all(value, expected):
    assert canary._as_float(value) == expected


@pytest.mark.parametrize("minimum", [None, "abc", float("nan"), float("inf")])
def test_a_replay_parity_obligation_with_an_unusable_minimum_stays_unmet(minimum):
    unmet, certified = canary._unmet_obligations(
        [{"gate": shadow_parity.PARITY_GATE, "min_match_pct": minimum}], {"replay_parity_reports": ["r.json"]}
    )

    assert unmet == [f"{shadow_parity.PARITY_GATE}: min_match_pct malformed"]
    assert certified == []


def test_unparseable_or_non_mapping_promotion_files_are_skipped(tmp_path):
    (tmp_path / "broken.yaml").write_text("key: [unclosed\n")
    (tmp_path / "list.yaml").write_text("- a\n- b\n")
    (tmp_path / "off.yaml").write_text("alpha_id: off\nenabled: false\n")
    (tmp_path / "on.yaml").write_text("alpha_id: canary_on\nenabled: true\nweight: 0.02\n")

    loaded = CanaryMonitor(promotions_dir=str(tmp_path)).load_active_canaries()

    assert [c["alpha_id"] for c in loaded] == ["canary_on"]
    assert loaded[0]["_path"] == str(tmp_path / "on.yaml")


def test_a_failing_audit_log_does_not_undo_an_applied_decision(tmp_path, monkeypatch):
    path = tmp_path / "x.yaml"
    path.write_text(yaml.safe_dump({"alpha_id": "x", "enabled": True, "weight": 0.05, "rollback": {"a": 1}}))

    def explode(**kwargs):
        raise RuntimeError("audit store down")

    monkeypatch.setattr(audit_module, "log_canary_action", explode)

    CanaryMonitor(promotions_dir=str(tmp_path)).apply_decision(
        CanaryStatus(alpha_id="x", current_weight=0.05, state="rolled_back", reason="r", checks={})
    )

    written = yaml.safe_load(Path(path).read_text())
    assert (written["enabled"], written["weight"]) == (False, 0.0)
