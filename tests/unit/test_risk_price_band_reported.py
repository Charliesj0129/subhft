"""The engine says whether the market-relative price band can refuse an order.

``RiskEngine`` builds ``PriceBandValidator`` without an order book, so only the
absolute price caps apply. The effective-thresholds line listed the caps and said
nothing of the band, which reads as if it were in force.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

from hft_platform.risk import engine as engine_mod
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.validators import PriceBandValidator

_PROD_LIMITS = Path(__file__).resolve().parents[2] / "config" / "env" / "prod" / "strategy_limits.yaml"


def _engine() -> RiskEngine:
    with patch("hft_platform.recorder.audit.get_audit_writer", return_value=MagicMock()):
        return RiskEngine(str(_PROD_LIMITS), asyncio.Queue(), asyncio.Queue())


def test_a_band_without_a_book_is_reported_inactive_and_warned_at_boot() -> None:
    with patch.object(engine_mod, "logger") as log:
        engine = _engine()
    assert engine.effective_thresholds()["price_band"]["active"] is False
    assert [c.args[0] for c in log.warning.call_args_list].count("risk_price_band_inactive") == 1


def test_a_band_with_a_book_is_reported_active_without_a_warning() -> None:
    engine = _engine()
    (band,) = [v for v in engine.validators if isinstance(v, PriceBandValidator)]
    band.lob = MagicMock()
    with patch.object(engine_mod, "logger") as log:
        engine.log_effective_thresholds("test")
    assert engine.effective_thresholds()["price_band"] == {"active": True, "band_ticks": 20, "tick_size": 0.01}
    log.warning.assert_not_called()
