"""Measure GatewayService with synthetic risk/adapter, without broker I/O."""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from types import SimpleNamespace

import numpy as np
import structlog

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.risk.engine import RiskEngine


class SyntheticRisk:
    def __init__(self, intent: OrderIntent) -> None:
        self.decision = SimpleNamespace(approved=True, intent=intent)
        self.engine = RiskEngine.__new__(RiskEngine)
        self.engine._cmd_id_lock = None
        self.engine._monotonic_cmd_id = 0
        self.engine.storm_guard = SimpleNamespace(state=StormGuardState.NORMAL)
        self.engine._trace_sampler = None

    def evaluate(self, intent: OrderIntent) -> SimpleNamespace:
        return self.decision

    def create_command(self, intent: OrderIntent):
        return self.engine.create_command(intent)


class SyntheticAdapter:
    async def execute(self, cmd) -> bool:
        return True


async def run(samples_count: int) -> None:
    intent = OrderIntent(
        intent_id=1,
        strategy_id="benchmark",
        symbol="SYNTHETIC",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key="benchmark-0",
    )
    guard = SimpleNamespace(state=StormGuardState.NORMAL)
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=1, ttl_ms=0),
        risk_engine=SyntheticRisk(intent),
        order_adapter=SyntheticAdapter(),
        exposure_store=ExposureStore(global_max_notional=0),
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=guard,
        policy=GatewayPolicy(),
    )
    service._trace_sampler = None
    service._metrics_enabled = False
    service._policy._startup_holdoff_until = 0
    envelope = IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="synthetic")
    samples = np.empty(samples_count, dtype=np.int64)
    for i in range(samples_count):
        intent.idempotency_key = f"benchmark-{i}"
        start = time.perf_counter_ns()
        await service._process_envelope(envelope)
        samples[i] = time.perf_counter_ns() - start

        if service._exposure.release_by_order(intent.idempotency_key) != 1_000_000:
            raise RuntimeError("expected benchmark reservation was not released")
    if service._dispatched != samples_count or service._rejected:
        raise RuntimeError(f"gateway dispatched={service._dispatched}, rejected={service._rejected}")
    p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher")
    print(
        f"path=GatewayService_synthetic_dependencies samples={samples_count} timer=perf_counter_ns "
        f"p50_ns={p50} p99_ns={p99} p99.99_ns={p9999} dispatched={service._dispatched}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    asyncio.run(run(args.samples))


if __name__ == "__main__":
    main()
