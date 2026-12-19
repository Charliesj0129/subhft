"""Edge behaviour of AlphaDispatcher binding, dispatch and promotion loading."""

from __future__ import annotations

import math

from hft_platform.monitor import _alpha_dispatcher as ad
from hft_platform.monitor._alpha_dispatcher import AlphaDispatcher
from hft_platform.monitor._types import AlphaState, SymbolState, WatchlistSymbol


def _state(*alpha_ids: str) -> SymbolState:
    return SymbolState(symbol=WatchlistSymbol(code="TMFC6", name="TMF", product_type="future", alpha_ids=alpha_ids))


class _Diff:
    def __init__(self) -> None:
        self.calls = 0

    def update(self, bid_qty: float, ask_qty: float) -> float:
        self.calls += 1
        return bid_qty - ask_qty


class _Silent:
    def update(self, bid_qty: float) -> float | None:
        return None


class _NotANumber:
    def update(self, bid_qty: float) -> float:
        return math.nan


class _Infinite:
    def update(self, bid_qty: float) -> float:
        return math.inf


def test_weights_property_returns_a_copy():
    d = AlphaDispatcher()
    d._weights = {"a": 0.5}

    snapshot = d.weights
    snapshot["a"] = 99.0
    snapshot["z"] = 1.0

    assert d.weights == {"a": 0.5}


def test_bind_symbol_skips_alphas_that_were_not_loaded():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    sym = _state("missing", "diff")

    d.bind_symbol(sym)

    assert list(sym.alpha_states) == ["diff"]
    assert isinstance(sym.alpha_states["diff"].runtime, _Diff)
    assert sym.alpha_states["diff"]._dispatch_keys == ("bid_qty", "ask_qty")
    assert sym.alpha_states["diff"]._filtered_buf == {"bid_qty": 0.0, "ask_qty": 0.0}


def test_reset_symbol_rebinds_fresh_runtimes_and_clears_derived_state():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    d._weights = {"diff": 1.0}
    d._weighted_ids = ("diff",)
    sym = _state("diff")
    d.bind_symbol(sym)
    old_state = sym.alpha_states["diff"]
    d.dispatch(sym, {"bid_qty": 5.0, "ask_qty": 2.0})
    assert sym.sparkline_values() != []
    sym.composite = 3.0

    d.reset_symbol(sym)

    assert sym.composite == 0.0
    assert sym.sparkline_values() == []
    new_state = sym.alpha_states["diff"]
    assert new_state is not old_state
    assert new_state.runtime is not old_state.runtime
    assert new_state.runtime.calls == 0
    assert math.isnan(new_state.signal)


def test_dispatch_binds_lazily_when_no_alpha_state_exists():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    sym = _state("diff")

    d.dispatch(sym, {"bid_qty": 9.0, "ask_qty": 4.0})

    assert sym.alpha_states["diff"].signal == 5.0
    assert sym.alpha_states["diff"].runtime.calls == 1


def test_dispatch_creates_missing_state_for_loaded_alpha_when_others_exist():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff, "other": _Diff}
    sym = _state("other", "diff")
    sym.alpha_states["other"] = AlphaState(alpha_id="other", runtime=_Diff(), _dispatch_keys=("bid_qty", "ask_qty"))

    d.dispatch(sym, {"bid_qty": 7.0, "ask_qty": 1.0})

    created = sym.alpha_states["diff"]
    assert isinstance(created.runtime, _Diff)
    assert created._dispatch_keys == ("bid_qty", "ask_qty")
    assert created._filtered_buf == {"bid_qty": 7.0, "ask_qty": 1.0}
    assert created.signal == 6.0
    assert sym.alpha_states["other"].signal == 6.0


def test_dispatch_registers_runtime_less_state_for_unloaded_alpha():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    sym = _state("diff", "ghost")

    d.dispatch(sym, {"bid_qty": 3.0, "ask_qty": 1.0})
    d.dispatch(sym, {"bid_qty": 3.0, "ask_qty": 1.0})

    ghost = sym.alpha_states["ghost"]
    assert ghost.runtime is None
    assert ghost._dispatch_keys is None
    assert ghost._filtered_buf == {}
    assert math.isnan(ghost.signal)
    assert ghost.error_count == 0
    assert ghost.disabled is False
    assert sym.alpha_states["diff"].runtime.calls == 2


def test_dispatch_skips_disabled_alpha_and_keeps_its_state():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    sym = _state("diff")
    d.bind_symbol(sym)
    astate = sym.alpha_states["diff"]
    astate.disabled = True
    astate.signal = 1.25

    d.dispatch(sym, {"bid_qty": 8.0, "ask_qty": 1.0})

    assert astate.runtime.calls == 0
    assert astate.signal == 1.25


def test_dispatch_excludes_disabled_alpha_from_composite():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    d._weights = {"diff": 1.0}
    d._weighted_ids = ("diff",)
    sym = _state("diff")
    d.bind_symbol(sym)
    sym.alpha_states["diff"].disabled = True
    sym.composite = 4.0

    d.dispatch(sym, {"bid_qty": 8.0, "ask_qty": 1.0})

    assert sym.composite == 0.0


def test_call_alpha_returns_none_without_runtime():
    astate = AlphaState(alpha_id="x", runtime=None)

    assert ad._call_alpha(astate, {"bid_qty": 1.0}) is None


def test_call_alpha_returns_none_when_alpha_returns_none():
    sym = _state("silent")
    d = AlphaDispatcher()
    d._alpha_classes = {"silent": _Silent}
    d.bind_symbol(sym)

    assert ad._call_alpha(sym.alpha_states["silent"], {"bid_qty": 1.0}) is None


def test_call_alpha_passes_through_non_finite_results_as_floats():
    d = AlphaDispatcher()
    d._alpha_classes = {"nan": _NotANumber, "inf": _Infinite}
    sym = _state("nan", "inf")
    d.bind_symbol(sym)

    nan_result = ad._call_alpha(sym.alpha_states["nan"], {"bid_qty": 1.0})
    inf_result = ad._call_alpha(sym.alpha_states["inf"], {"bid_qty": 1.0})

    assert isinstance(nan_result, float) and math.isnan(nan_result)
    assert inf_result == math.inf


def test_repeated_none_results_disable_alpha_after_threshold():
    d = AlphaDispatcher()
    d._alpha_classes = {"silent": _Silent}
    sym = _state("silent")
    d.bind_symbol(sym)

    for _ in range(ad._MAX_CONSECUTIVE_ERRORS - 1):
        d.dispatch(sym, {"bid_qty": 1.0})
    assert sym.alpha_states["silent"].disabled is False

    d.dispatch(sym, {"bid_qty": 1.0})

    assert sym.alpha_states["silent"].disabled is True
    assert math.isnan(sym.alpha_states["silent"].signal)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_load_promotion_weights_missing_directory_gives_empty_mapping(tmp_path):
    assert ad._load_promotion_weights(tmp_path / "does_not_exist") == {}


def test_load_promotion_weights_reads_only_enabled_complete_dict_files(tmp_path):
    _write(tmp_path / "a.yaml", "enabled: true\nalpha_id: alpha_a\nweight: 0.25\n")
    _write(tmp_path / "nested" / "b.yaml", "enabled: true\nalpha_id: alpha_b\nweight: '0.5'\n")
    _write(tmp_path / "disabled.yaml", "enabled: false\nalpha_id: alpha_off\nweight: 1.0\n")
    _write(tmp_path / "no_weight.yaml", "enabled: true\nalpha_id: alpha_nw\n")
    _write(tmp_path / "no_alpha.yaml", "enabled: true\nweight: 1.0\n")
    _write(tmp_path / "a_list.yaml", "- enabled\n- alpha_id\n")
    _write(tmp_path / "empty.yaml", "")
    _write(tmp_path / "bad_weight.yaml", "enabled: true\nalpha_id: alpha_bad\nweight: heavy\n")
    _write(tmp_path / "broken.yaml", "enabled: [unclosed\n")
    _write(tmp_path / "ignored.txt", "enabled: true\nalpha_id: alpha_txt\nweight: 1.0\n")

    weights = ad._load_promotion_weights(tmp_path)

    assert weights == {"alpha_a": 0.25, "alpha_b": 0.5}


def test_load_promotion_weights_later_file_overrides_same_alpha(tmp_path):
    _write(tmp_path / "01.yaml", "enabled: true\nalpha_id: dup\nweight: 0.1\n")
    _write(tmp_path / "02.yaml", "enabled: true\nalpha_id: dup\nweight: 0.9\n")

    assert ad._load_promotion_weights(tmp_path) == {"dup": 0.9}


def test_call_alpha_uses_defaults_then_last_seen_value_for_absent_payload_keys():
    d = AlphaDispatcher()
    d._alpha_classes = {"diff": _Diff}
    sym = _state("diff")
    d.bind_symbol(sym)
    astate = sym.alpha_states["diff"]

    first = ad._call_alpha(astate, {"bid_qty": 4.0})
    second = ad._call_alpha(astate, {"ask_qty": 1.0, "unrelated": 99.0})

    assert first == 4.0
    assert second == 3.0
    assert astate._filtered_buf == {"bid_qty": 4.0, "ask_qty": 1.0}
