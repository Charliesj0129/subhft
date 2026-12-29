"""Rule specs that are malformed, partly listed or filtered must say so and add only what they can justify."""

from __future__ import annotations

from datetime import date

import pytest

from hft_platform.config._symbols_expansion import _expand_synthetic, _parse_selector, build_entry, expand_spec
from hft_platform.config._symbols_types import ContractIndex, FilterSpec, SymbolBuildResult


def _future(code: str, delivery: int, **extra: object) -> dict:
    return {"code": code, "type": "future", "root": "TXF", "delivery_date": delivery, **extra}


def _option(code: str, strike: object, right: str = "C", **extra: object) -> dict:
    return {
        "code": code,
        "type": "option",
        "root": "TXO",
        "strike": strike,
        "right": right,
        "delivery_date": 20270120,
        **extra,
    }


def _index(*contracts: dict) -> ContractIndex:
    return ContractIndex(contracts=list(contracts), as_of=date(2027, 1, 1))


def _expand(spec: str, *contracts: dict) -> SymbolBuildResult:
    result = SymbolBuildResult()
    expand_spec(spec, {}, _index(*contracts) if contracts else None, result)
    return result


@pytest.mark.parametrize(
    "spec, error",
    [
        ("@@", "Invalid rule spec"),
        ("OPT@", "Option rule missing root"),
        ("SYNTH@", "Synthetic rule missing count"),
        ("SYNTH@many", "Invalid synthetic count"),
        ("SYNTH@0", "Synthetic count must be positive"),
        ("FUT@", "Futures rule missing root"),
        ("TXF@", "Unknown rule spec"),
    ],
)
def test_malformed_rules_add_nothing_and_name_the_problem(spec, error):
    result = _expand(spec)

    assert result.symbols == []
    assert len(result.errors) == 1 and result.errors[0].startswith(error)


@pytest.mark.parametrize("spec", ["TXF@roll", "FUT@TXF@roll"])
def test_roll_moves_to_the_next_month_when_the_front_is_about_to_expire(spec):
    result = _expand(spec, _future("TXFA7", 20270104), _future("TXFB7", 20270217))

    assert [entry["code"] for entry in result.symbols] == ["TXFB7"]
    assert "next_month" in result.symbols[0]["tags"]


def test_a_futures_chain_with_only_expired_contracts_is_an_error():
    result = _expand("TXF@front", _future("TXFL6", 20261216))

    assert result.symbols == []
    assert result.errors == ["No active (non-expired) futures contracts for root TXF"]


def test_a_futures_month_that_the_filters_empty_is_left_out():
    result = SymbolBuildResult()
    filters = FilterSpec(numeric_min={"volume": 1.0})

    expand_spec("TXF@front", {}, _index(_future("TXFA7", 20270120)), result, filters)

    assert result.symbols == []


def test_a_literal_code_dropped_by_filters_is_left_out():
    result = SymbolBuildResult()

    expand_spec("2330", {}, None, result, FilterSpec(numeric_min={"volume": 1.0}))

    assert result.symbols == []


def test_a_negative_offset_after_plus_minus_sets_the_window_width():
    assert _parse_selector("atm+/-3") == ("ATM", 3)
    assert _parse_selector("ATM") == ("ATM", 0)


def test_an_empty_code_builds_no_entry_and_option_gaps_are_reported():
    result = SymbolBuildResult()

    assert build_entry("", {}, None, result) is None
    entry = build_entry("ZZZ1", {"root": "TXO"}, {"type": "option"}, result)

    assert entry["underlying"] == "TX"
    assert entry["point_value"] == 50
    assert result.warnings == [
        "Missing strike for option ZZZ1",
        "Missing expiry for option ZZZ1",
        "Defaulted exchange for ZZZ1 to FUT",
    ]


def test_options_with_no_usable_strike_are_refused():
    result = _expand("OPT@TXO@near@ATM", _option("TXO-a", None), _option("TXO-b", "n/a"))

    assert result.symbols == []
    assert result.errors == ["No strike data for options root TXO"]


def test_an_unlisted_option_month_is_skipped_and_an_unknown_one_is_an_error():
    contracts = (_option("TXO18000A7", 18000),)

    unlisted = _expand("OPT@TXO@next@ATM", *contracts)
    unknown = _expand("OPT@TXO@someday@ATM", *contracts)

    assert unlisted.errors == [] and "unavailable" in unlisted.warnings[0]
    assert unknown.errors == ["Unknown options month selector: someday (TXO)"]


def test_strikes_given_under_strike_price_are_selected_and_rows_without_a_side_are_not():
    keyed = _option("TXO18000A7", None)
    del keyed["strike"]
    keyed["strike_price"] = 18000
    result = _expand("OPT@TXO@near@ATM", keyed, _option("TXO-bad", "n/a"), _option("TXO-side", 18000, right="?"))

    assert [entry["code"] for entry in result.symbols] == ["TXO18000A7"]


def test_synthetic_specs_produce_numbered_simulation_symbols():
    result = SymbolBuildResult()

    _expand_synthetic("synth", 2, {"exchange": None}, result)

    assert [entry["code"] for entry in result.symbols] == ["SYNTH0001", "SYNTH0002"]
