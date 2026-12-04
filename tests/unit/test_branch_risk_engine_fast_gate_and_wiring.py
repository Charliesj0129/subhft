"""RiskEngine wiring edges: FastGate exemptions, shared scale cache, reducing-order predicate."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk import engine as engine_module
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import PriceBandValidator

SCALE = 10_000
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


class _RejectEverythingGate:
    def __init__(self) -> None:
        self.checked: list[tuple[int, int]] = []

    def check(self, price_scaled: int, qty: int) -> tuple[bool, int]:
        self.checked.append((price_scaled, qty))
        return False, 2


class _SlottedValidator:
    __slots__ = ()

    def __init__(self, config, price_scale_provider=None, **kwargs) -> None:
        pass

    def check(self, intent):
        return True, "OK"


def _engine(tmp_path, *, position: int = 5) -> RiskEngine:
    cfg = tmp_path / "risk.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    return RiskEngine(
        str(cfg),
        asyncio.Queue(),
        asyncio.Queue(),
        position_provider=lambda symbol, strategy_id: position,
    )


def _intent(intent_type=IntentType.NEW, side=Side.BUY, price=100 * SCALE, qty=1) -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="2330",
        intent_type=intent_type,
        side=side,
        price=price,
        qty=qty,
        tif=TIF.ROD,
    )


def test_cancel_is_never_priced_by_the_fast_gate_even_if_it_were_not_exempted(tmp_path):
    engine = _engine(tmp_path)
    gate = _RejectEverythingGate()
    engine._fast_gate = gate
    engine._fast_path_exempt = lambda intent: False
    cancel = _intent(IntentType.CANCEL, price=0, qty=0)

    decision = engine.evaluate(cancel)

    assert decision.approved is True
    assert gate.checked == []


def test_new_order_with_a_bad_price_is_rejected_by_the_fast_gate_with_its_reason(tmp_path):
    engine = _engine(tmp_path)
    gate = _RejectEverythingGate()
    engine._fast_gate = gate
    engine._fast_path_exempt = lambda intent: False

    decision = engine.evaluate(_intent(price=1))

    assert decision.approved is False
    assert decision.reason_code == "FASTGATE_BAD_PRICE_NEG"
    assert gate.checked == [(1, 1)]


def test_a_reducing_order_bypasses_the_fast_gate(tmp_path):
    engine = _engine(tmp_path, position=5)
    gate = _RejectEverythingGate()
    engine._fast_gate = gate

    decision = engine.evaluate(_intent(side=Side.SELL, qty=1))

    assert decision.approved is True
    assert gate.checked == []


@pytest.mark.parametrize("qty", [0, -1])
def test_fast_path_exemption_is_refused_for_a_nonpositive_quantity(tmp_path, qty):
    engine = _engine(tmp_path, position=5)
    intent = SimpleNamespace(intent_type=IntentType.NEW, qty=qty, symbol="2330", side=Side.SELL, strategy_id="s1")

    assert engine._fast_path_exempt(intent) is False


def test_fast_path_exemption_is_refused_when_the_symbol_is_missing(tmp_path):
    engine = _engine(tmp_path, position=5)
    intent = SimpleNamespace(intent_type=IntentType.NEW, qty=1, symbol="", side=Side.SELL, strategy_id="s1")

    assert engine._fast_path_exempt(intent) is False


def test_fast_path_exemption_is_granted_to_cancel_force_flat_and_true_covers_only(tmp_path):
    engine = _engine(tmp_path, position=5)

    assert engine._fast_path_exempt(_intent(IntentType.CANCEL, price=0, qty=0)) is True
    assert engine._fast_path_exempt(_intent(IntentType.FORCE_FLAT, side=Side.SELL)) is True
    assert engine._fast_path_exempt(_intent(side=Side.SELL, qty=5)) is True
    assert engine._fast_path_exempt(_intent(side=Side.SELL, qty=6)) is False
    assert engine._fast_path_exempt(_intent(side=Side.BUY, qty=1)) is False


def test_fast_path_exemption_is_refused_when_the_position_cannot_be_read(tmp_path):
    engine = _engine(tmp_path)

    def broken(symbol, strategy_id):
        raise RuntimeError("position store unavailable")

    engine._position_provider = broken

    assert engine._fast_path_exempt(_intent(side=Side.SELL, qty=1)) is False


def test_validators_share_one_scale_cache_and_a_validator_without_a_slot_for_it_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(engine_module, "ExpiringContractValidator", _SlottedValidator)

    engine = _engine(tmp_path)

    sharing = [v for v in engine.validators if hasattr(v, "_shared_scale_cache")]
    assert len(sharing) == len(engine.validators) - 1
    assert len({id(v._shared_scale_cache) for v in sharing}) == 1
    assert isinstance(engine.validators[-1], _SlottedValidator)


def test_every_real_validator_shares_the_engines_scale_cache(tmp_path):
    engine = _engine(tmp_path)

    caches = {id(v._shared_scale_cache) for v in engine.validators}
    band = next(v for v in engine.validators if isinstance(v, PriceBandValidator))
    band._shared_scale_cache["2330"] = 10_000

    assert len(caches) == 1
    assert all(v._shared_scale_cache.get("2330") == 10_000 for v in engine.validators)
