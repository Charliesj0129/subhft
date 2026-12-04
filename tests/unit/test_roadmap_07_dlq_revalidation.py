"""Delayed orders must pass the current complete risk decision before replay."""

import asyncio
import time
from unittest.mock import Mock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.risk.engine import RiskEngine


@pytest.mark.parametrize("failure", ["reload", "greeks", "fast_gate"])
def test_dlq_replay_rejects_when_current_risk_gate_fails(tmp_path, failure):
    config = tmp_path / "risk.yaml"
    config.write_text("global_defaults:\n  max_position_lots: 1\n")
    feedback = asyncio.Queue()
    engine = RiskEngine(
        str(config), asyncio.Queue(), asyncio.Queue(), position_provider=lambda *_: 0, rejection_sink=feedback
    )
    intent = OrderIntent(1, "strategy", "TXF", IntentType.NEW, Side.BUY, 10000, 1, TIF.LIMIT)
    assert engine.evaluate(intent).approved
    engine._order_dlq.append((engine.create_command(intent), time.monotonic_ns()))

    if failure == "reload":
        with pytest.raises(ValueError):
            engine.on_config_reload({"global_defaults": {"max_position_lots": "invalid"}})
    elif failure == "greeks":
        engine._greeks_validator = Mock()
        engine._greeks_validator.check.return_value = (False, "GREEKS_LIMIT")
    else:
        engine._fast_gate = Mock()
        engine._fast_gate.check.return_value = (False, 1)

    engine._drain_order_dlq()

    assert engine.order_queue.empty()
    assert not engine._order_dlq
    assert feedback.get_nowait().reason_code == "dlq_revalidation_failed"
