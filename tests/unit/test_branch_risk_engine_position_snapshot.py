"""RiskEngine position snapshot: malformed rows fail closed, foreign rows are skipped.

The engine sums a strategy's net position in one symbol from the position store
and from the recovered-lot map. A malformed row must raise (callers treat that
as "cannot prove this reduces exposure"), and rows for another symbol or
strategy must not leak into the answer. The lock is always released.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import Side
from hft_platform.risk.engine import RiskEngine, _feedback_side

CONFIG = """
global_defaults:
  max_price_cap: 5000.0
  tick_size: 0.01
  price_band_ticks: 20
risk:
  max_order_size: 100
  max_position: 200
  max_notional: 10000000
"""


def _engine(tmp_path, provider) -> RiskEngine:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    return RiskEngine(str(cfg), asyncio.Queue(), asyncio.Queue(), position_provider=provider)


def _pos(symbol, strategy_id, net_qty) -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, strategy_id=strategy_id, net_qty=net_qty)


def _store(positions=None, recovery=None) -> SimpleNamespace:
    return SimpleNamespace(
        positions=positions if positions is not None else {},
        _recovery_positions=recovery if recovery is not None else {},
        _fill_lock=threading.Lock(),
    )


def _recovered(symbol, strategy_id, net_qty) -> dict:
    return {"symbol": symbol, "strategy_id": strategy_id, "net_qty": net_qty}


def test_snapshot_sums_only_the_matching_symbol_and_strategy_across_both_maps(tmp_path):
    store = _store(
        positions={
            "a": _pos("TMFK6", "s1", 3),
            "b": _pos("MXFK6", "s1", 40),
            "c": _pos("TMFK6", "other", 50),
            "d": _pos("TMFK6", "s1", -1),
        },
        recovery={
            "r1": _recovered("TMFK6", "s1", 5),
            "r2": _recovered("MXFK6", "s1", 60),
            "r3": _recovered("TMFK6", "other", 70),
        },
    )
    engine = _engine(tmp_path, store)

    assert engine._current_strategy_symbol_net_position("TMFK6", "s1") == 7
    assert store._fill_lock.locked() is False


@pytest.mark.parametrize("bad_symbol", ["", None, 123])
def test_snapshot_rejects_a_position_row_without_a_usable_symbol(tmp_path, bad_symbol):
    store = _store(positions={"a": _pos(bad_symbol, "s1", 1)})
    engine = _engine(tmp_path, store)

    with pytest.raises(ValueError, match="position has invalid symbol"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")
    assert store._fill_lock.locked() is False


@pytest.mark.parametrize("bad_owner", ["", None, 7])
def test_snapshot_rejects_a_position_row_without_a_usable_strategy(tmp_path, bad_owner):
    store = _store(positions={"a": _pos("TMFK6", bad_owner, 1)})
    engine = _engine(tmp_path, store)

    with pytest.raises(ValueError, match="position has invalid strategy"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")
    assert store._fill_lock.locked() is False


def test_snapshot_rejects_a_recovered_row_that_is_not_a_mapping(tmp_path):
    store = _store(recovery={"r": ["TMFK6", "s1", 1]})
    engine = _engine(tmp_path, store)

    with pytest.raises(ValueError, match="invalid recovery position"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")
    assert store._fill_lock.locked() is False


@pytest.mark.parametrize("bad_symbol", ["", None, 5])
def test_snapshot_rejects_a_recovered_row_without_a_usable_symbol(tmp_path, bad_symbol):
    store = _store(recovery={"r": _recovered(bad_symbol, "s1", 1)})
    engine = _engine(tmp_path, store)

    with pytest.raises(ValueError, match="recovery position has no symbol"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


@pytest.mark.parametrize("bad_owner", ["", None, 9])
def test_snapshot_rejects_a_recovered_row_without_a_usable_strategy(tmp_path, bad_owner):
    store = _store(recovery={"r": _recovered("TMFK6", bad_owner, 1)})
    engine = _engine(tmp_path, store)

    with pytest.raises(ValueError, match="recovery position has invalid strategy"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


def test_snapshot_rejects_a_recovered_quantity_that_is_not_an_integer(tmp_path):
    store = _store(recovery={"r": _recovered("TMFK6", "s1", 1.0)})
    engine = _engine(tmp_path, store)

    with pytest.raises(TypeError, match="not an integer"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


def test_snapshot_does_not_block_when_the_fill_lock_is_held_elsewhere(tmp_path):
    store = _store(positions={"a": _pos("TMFK6", "s1", 1)})
    engine = _engine(tmp_path, store)
    store._fill_lock.acquire()
    try:
        with pytest.raises(RuntimeError, match="position snapshot unavailable"):
            engine._current_strategy_symbol_net_position("TMFK6", "s1")
    finally:
        store._fill_lock.release()


def test_snapshot_refuses_a_recovery_map_that_is_not_a_dict(tmp_path):
    store = _store()
    store._recovery_positions = [("TMFK6", "s1", 1)]
    engine = _engine(tmp_path, store)

    with pytest.raises(RuntimeError, match="recovery positions unavailable"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


@pytest.mark.parametrize("bad_symbol", ["", None, 123])
def test_plain_position_store_rejects_a_row_without_a_usable_symbol(tmp_path, bad_symbol):
    provider = SimpleNamespace(positions={"a": _pos(bad_symbol, "s1", 1)})
    engine = _engine(tmp_path, provider)

    with pytest.raises(ValueError, match="position has invalid symbol"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


def test_plain_position_store_skips_other_symbols_and_strategies(tmp_path):
    provider = SimpleNamespace(
        positions={
            "a": _pos("TMFK6", "s1", 2),
            "b": _pos("MXFK6", "s1", 30),
            "c": _pos("TMFK6", "other", 400),
        }
    )
    engine = _engine(tmp_path, provider)

    assert engine._current_strategy_symbol_net_position("TMFK6", "s1") == 2


def test_missing_position_provider_fails_closed(tmp_path):
    engine = _engine(tmp_path, None)

    with pytest.raises(RuntimeError, match="position provider unavailable"):
        engine._current_strategy_symbol_net_position("TMFK6", "s1")


def test_feedback_side_is_none_when_the_intent_carries_no_side():
    assert _feedback_side(SimpleNamespace(side=None)) is None


def test_feedback_side_is_none_for_a_value_that_is_not_a_side():
    assert _feedback_side(SimpleNamespace(side=7)) is None
    assert _feedback_side(SimpleNamespace(side="not-a-number")) is None


def test_feedback_side_maps_real_sides_and_typed_tuples():
    assert _feedback_side(SimpleNamespace(side=Side.BUY)) == Side.BUY
    assert _feedback_side(SimpleNamespace(side=Side.SELL)) == Side.SELL
    typed = ("typed_intent_v1", 1, "s1", "TMFK6", 0, int(Side.SELL))
    assert _feedback_side(typed) == Side.SELL
