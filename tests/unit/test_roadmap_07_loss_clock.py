"""A stale mark must not hide losses when the wall clock changes."""

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import DailyLossLimitValidator


@pytest.mark.parametrize("wall_change,mono_change", [(-1, 1), (0, 6_000_000_000), (0, -1)])
def test_risk_rejects_stale_loss_when_wall_clock_is_unreliable(tmp_path, monkeypatch, wall_change, mono_change):
    clock = {"wall": 1_800_000_000_000_000_000, "mono": 100_000_000_000}
    monkeypatch.setattr(timebase, "now_ns", lambda: clock["wall"])
    monkeypatch.setattr(timebase, "monotonic_ns", lambda: clock["mono"])
    config = tmp_path / "risk.yaml"
    config.write_text(
        "global_defaults:\n  max_position_lots: 1\n"
        "intraday_pnl:\n  soft_limit_ntd: 5000\n  hard_limit_ntd: 1000\n  price_scale: 10000\n"
    )
    engine = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0)
    validator = next(v for v in engine.validators if isinstance(v, DailyLossLimitValidator))
    intent = OrderIntent(1, "strategy", "LOCAL", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    validator.update_unrealized(-8_000_000)
    validator.record_pnl("strategy", -8_000_000)
    assert engine.evaluate(intent).approved

    clock["wall"] += wall_change
    clock["mono"] += mono_change
    decision = engine.evaluate(intent)
    assert not decision.approved
    assert decision.reason_code.startswith("DAILY_LOSS_LIMIT_EXCEEDED")
    cancel = OrderIntent(2, "strategy", "LOCAL", IntentType.CANCEL, Side.BUY, 0, 0, TIF.LIMIT)
    assert engine.evaluate(cancel).approved
