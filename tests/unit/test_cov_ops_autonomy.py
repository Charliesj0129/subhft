"""Coverage tests for hft_platform.ops.autonomy.AutonomyTransition.to_dict."""

from __future__ import annotations

import pytest

from hft_platform.ops.autonomy import AutonomyMode, AutonomyTransition


def test_to_dict_serialises_enum_values_as_plain_strings() -> None:
    transition = AutonomyTransition(
        scope="strategy:alpha",
        from_mode=AutonomyMode.NORMAL,
        to_mode=AutonomyMode.STRATEGY_QUARANTINED,
        reason="strategy_exception",
        manual_rearm_required=False,
    )

    payload = transition.to_dict()

    assert payload == {
        "scope": "strategy:alpha",
        "from_mode": "NORMAL",
        "to_mode": "STRATEGY_QUARANTINED",
        "reason": "strategy_exception",
        "manual_rearm_required": False,
    }
    assert type(payload["from_mode"]) is str
    assert type(payload["to_mode"]) is str


def test_to_dict_of_platform_reduce_only_requires_manual_rearm_by_default() -> None:
    payload = AutonomyTransition.enter_platform_reduce_only("pnl_soft_limit").to_dict()

    assert payload["to_mode"] == "PLATFORM_REDUCE_ONLY"
    assert payload["manual_rearm_required"] is True
    assert payload["scope"] == "platform"


def test_to_dict_of_exit_does_not_require_manual_rearm() -> None:
    payload = AutonomyTransition.exit_platform_reduce_only("restored_from_runtime_state").to_dict()

    assert payload["from_mode"] == "PLATFORM_REDUCE_ONLY"
    assert payload["to_mode"] == "NORMAL"
    assert payload["manual_rearm_required"] is False


def test_transition_is_frozen() -> None:
    transition = AutonomyTransition.enter_platform_reduce_only("manual_operator")

    with pytest.raises(AttributeError):
        transition.reason = "other"
