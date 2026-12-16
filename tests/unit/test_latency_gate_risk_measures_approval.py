"""The latency gate's RiskEngine must time the path that approves an order.

Until 2026-12 the benchmark RiskEngine had no position provider, so every NEW intent was rejected
fail-closed with POSITION_UNAVAILABLE and the 50 us gate timed a rejection. These tests run in the
unit suite so the fixture cannot drift back without a failure, whatever the latency job does.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from typing import Any

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.core import timebase
from hft_platform.risk.engine import RiskEngine

_BENCH_CONFTEST = Path(__file__).resolve().parents[1] / "bench" / "conftest.py"


def _load_bench_helpers() -> Any:
    spec = importlib.util.spec_from_file_location("bench_conftest_helpers", _BENCH_CONFTEST)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def bench() -> Any:
    return _load_bench_helpers()


def _cancel_intent() -> OrderIntent:
    return OrderIntent(
        intent_id=999,
        strategy_id="bench_strat",
        symbol="2330",
        intent_type=IntentType.CANCEL,
        side=Side.BUY,
        price=0,
        qty=0,
        tif=TIF.LIMIT,
        timestamp_ns=timebase.now_ns(),
        target_order_id="order-1",
    )


def test_bench_risk_engine_approves_the_benchmark_new_intent(bench: Any, tmp_path: Path) -> None:
    engine = bench.build_bench_risk_engine(bench.write_bench_risk_config(tmp_path))
    decision = engine.evaluate(bench.make_bench_intent())
    assert decision.approved, decision.reason_code


def test_bench_risk_engine_approves_the_benchmark_cancel(bench: Any, tmp_path: Path) -> None:
    engine = bench.build_bench_risk_engine(bench.write_bench_risk_config(tmp_path))
    decision = engine.evaluate(_cancel_intent())
    assert decision.approved, decision.reason_code


def test_an_engine_without_a_position_provider_rejects_the_same_intent(bench: Any, tmp_path: Path) -> None:
    """The case the gate used to time: shows the approval tests above can fail."""
    engine = RiskEngine(
        config_path=bench.write_bench_risk_config(tmp_path),
        intent_queue=asyncio.Queue(),
        order_queue=asyncio.Queue(),
    )
    decision = engine.evaluate(bench.make_bench_intent())
    assert not decision.approved
    assert decision.reason_code == "POSITION_UNAVAILABLE"
