from __future__ import annotations

import pytest

from hft_platform.alpha import strategy_spec as spec_mod


def _validation_errors(plan):
    errors: list[str] = []
    spec_mod._check_validation_block({"validation_plan": plan}, errors)
    return errors


def test_a_validation_plan_that_is_not_a_mapping_is_left_to_the_presence_check():
    errors: list[str] = []

    spec_mod._check_validation_block({"validation_plan": "text"}, errors)
    spec_mod._check_validation_block({}, errors)

    assert errors == []


def test_sample_targets_and_gates_of_the_wrong_type_are_not_inspected():
    errors = _validation_errors({"sample_targets": "many", "required_gates": "gate_c"})

    assert not any("sample_targets." in e or "required_gates" in e for e in errors)


@pytest.mark.parametrize(
    ("gates", "expected"),
    [
        (
            [],
            ["validation_plan.required_gates: missing or empty", "validation_plan.required_gates: must list >=1 gate"],
        ),
        (
            ["gate_c", 3, "  "],
            ["validation_plan.required_gates[1] not a string", "validation_plan.required_gates[2] not a string"],
        ),
        (["gate_c"], []),
    ],
)
def test_required_gates_must_be_a_non_empty_list_of_names(gates, expected):
    errors = [e for e in _validation_errors({"required_gates": gates}) if "required_gates" in e]

    assert errors == expected


def _leg_errors(*legs, **spec):
    errors: list[str] = []
    spec_mod._check_legs({"legs": list(legs), **spec}, errors)
    return errors


def _option(**overrides):
    base = {"right": "C", "strike": 20000, "expiry": "2026-12-16"}
    base.update(overrides)
    return base


def _leg(**overrides):
    base = {"symbol": "TXO", "side": "long", "qty": 1}
    base.update(overrides)
    return base


def test_a_leg_symbol_must_be_a_non_empty_string():
    errors = _leg_errors(_leg(symbol=5), _leg(symbol="  "))

    assert "legs[0].symbol must be a non-empty string" in errors
    assert "legs[1].symbol must be a non-empty string" in errors


def test_an_option_payload_must_be_a_mapping_and_stops_further_checks_for_that_leg():
    errors = _leg_errors(_leg(option="CALL"), _leg(), greeks_exposure={})

    assert errors == ["legs[0].option must be a mapping"]


def test_a_boolean_strike_is_rejected_as_not_numeric():
    errors = _leg_errors(_leg(option=_option(strike=True)), _leg(), greeks_exposure={})

    assert errors == ["legs[0].option.strike must be numeric (got bool)"]


def test_a_text_strike_is_rejected_as_not_numeric():
    errors = _leg_errors(_leg(option=_option(strike="20000")), _leg(), greeks_exposure={})

    assert errors == ["legs[0].option.strike must be numeric"]


def _call(strike, expiry):
    return _leg(option=_option(right="C", strike=strike, expiry=expiry))


def _put(strike, expiry):
    return _leg(option=_option(right="P", strike=strike, expiry=expiry))


@pytest.mark.parametrize(
    ("legs", "shape"),
    [
        ([_call(1, "e1"), _put(1, "e1")], "straddle"),
        ([_call(1, "e1"), _put(2, "e1")], "strangle"),
        ([_call(1, "e1"), _call(1, "e2")], "calendar"),
        ([_call(1, "e1"), _call(2, "e1")], "vertical_spread"),
        ([_call(1, "e1"), _call(1, "e1")], "options_multi"),
        ([_call(1, "e1"), _call(2, "e2")], "options_multi"),
        ([_call(1, "e1"), _leg()], "options_multi"),
        ([_call(1, "e1"), _call(2, "e1"), _put(3, "e1")], "options_multi"),
        ([_leg(), _leg(symbol="TXF")], "multi_leg_futures"),
        ([_leg()], "single"),
    ],
)
def test_the_strategy_shape_is_read_from_the_legs(legs, shape):
    assert spec_mod.classify_strategy_shape({"legs": legs}) == shape
