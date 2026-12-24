"""Compare a NEW-only Numba prototype with GatewayService on synthetic inputs.

This does not cover async broker submission, AMEND/CANCEL, recovery, production
risk validators, concurrency, or terminal identity. No live service is wired.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import time
from types import SimpleNamespace

import numpy as np
import structlog
from numba import njit

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.hotpath._intrinsics import rdtsc, read_tsc
from hft_platform.hotpath.layout import CMD_KIND, CMD_PRICE, CMD_QTY, CMD_WIDTH, OP_NEW, SIDE_BUY
from hft_platform.hotpath.order_gate import ADMITTED, ST_EXPOSURE, admit_new, new_gate_state, release_terminal
from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL


class SyntheticRisk:
    def __init__(self):
        self.approved = True

    def evaluate(self, intent):
        return SimpleNamespace(approved=self.approved, reason_code="SYNTHETIC", intent=intent)

    def create_command(self, intent):
        return SimpleNamespace(cmd_id=intent.intent_id, intent=intent)


class SyntheticAdapter:
    def __init__(self):
        self.calls = 0
        self.last = None

    async def execute(self, cmd):
        self.calls += 1
        self.last = cmd
        return True


@njit(cache=True, nogil=True)
def measure(samples, wm, tab, st, commands, cursors, globals_):
    failures = 0
    for i in range(samples.size):
        cursors[TAIL] = cursors[HEAD]
        start = rdtsc()
        accepted = admit_new(
            wm, tab, st, 0, i + 1, False, True, 0, SIDE_BUY, 10, 1, 1, 100, 0, commands, cursors, globals_
        )
        end = rdtsc()
        samples[i] = end - start
        failures += accepted != ADMITTED
        release_terminal(tab, st, 0, i + 1)
    return failures


async def shadow(count):
    risk = SyntheticRisk()
    adapter = SyntheticAdapter()
    exposure = ExposureStore(global_max_notional=100)
    guard = SimpleNamespace(state=StormGuardState.NORMAL)
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=1, ttl_ms=0),
        risk_engine=risk,
        order_adapter=adapter,
        exposure_store=exposure,
        dedup_store=IdempotencyStore(persist_enabled=False),
        storm_guard=guard,
        policy=policy,
    )
    service._metrics_enabled = False
    service._trace_sampler = None
    wm, tab, st = new_gate_state(1, 64)
    commands = np.zeros((64, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)
    admit_new(wm, tab, st, 0, 1 << 40, False, True, 0, SIDE_BUY, 10, 1, 1, 100, 0, commands, cursors, globals_)
    release_terminal(tab, st, 0, 1 << 40)
    kernel_ns = np.empty(count, dtype=np.int64)
    python_ns = np.empty(count, dtype=np.int64)
    mismatches = 0
    for i in range(count):
        cursors[TAIL] = cursors[HEAD]
        halted = i % 7 == 0
        price = 101 if i % 5 == 0 else 10
        approved = i % 11 != 0
        guard.state = StormGuardState.HALT if halted else StormGuardState.NORMAL
        risk.approved = approved
        intent = OrderIntent(
            intent_id=i + 1,
            strategy_id="benchmark",
            symbol="TX",
            intent_type=IntentType.NEW,
            side=Side.BUY,
            price=price,
            qty=1,
            tif=TIF.LIMIT,
            idempotency_key=f"shadow-{i}",
        )
        before = adapter.calls
        start = time.perf_counter_ns()
        await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="shadow"))
        python_ns[i] = time.perf_counter_ns() - start
        start = time.perf_counter_ns()
        accepted = admit_new(
            wm,
            tab,
            st,
            0,
            (1 << 41) + i,
            halted,
            approved,
            0,
            SIDE_BUY,
            price,
            1,
            1,
            100,
            0,
            commands,
            cursors,
            globals_,
        )
        kernel_ns[i] = time.perf_counter_ns() - start
        python_accepted = adapter.calls != before
        mismatches += (accepted == ADMITTED) != python_accepted or st[ST_EXPOSURE] != exposure.global_notional
        if python_accepted:
            row = commands[(cursors[HEAD] - 1) & 63]
            mismatches += (
                row[CMD_KIND] != OP_NEW
                or row[CMD_PRICE] != adapter.last.intent.price
                or row[CMD_QTY] != adapter.last.intent.qty
            )
            exposure.release_by_order(intent.idempotency_key)
            release_terminal(tab, st, 0, (1 << 41) + i)
    for label, values in (("python_gateway", python_ns), ("numba_via_python", kernel_ns)):
        p50, p99, p9999 = np.percentile(values, (50, 99, 99.99), method="higher")
        print(f"path={label} samples={count} p50_ns={p50} p99_ns={p99} p99.99_ns={p9999}")
    print(f"shadow_cases={count} mismatches={mismatches} scope=synthetic_new_only")
    if mismatches:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=1_000_000)
    parser.add_argument("--shadow-cases", type=int, default=10_000)
    args = parser.parse_args()
    if args.samples < 1 or args.shadow_cases < 1:
        parser.error("counts must be positive")
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    asyncio.run(shadow(args.shadow_cases))
    wm, tab, st = new_gate_state(1, 64)
    commands = np.zeros((64, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)
    samples = np.empty(args.samples, dtype=np.int64)
    measure(samples[:1], wm, tab, st, commands, cursors, globals_)
    wm[0] = 0
    read_tsc()
    ns0 = time.perf_counter_ns()
    tsc0 = read_tsc()
    time.sleep(0.2)
    tsc1 = read_tsc()
    ns1 = time.perf_counter_ns()
    failures = measure(samples, wm, tab, st, commands, cursors, globals_)
    p50, p99, p9999 = np.percentile(samples, (50, 99, 99.99), method="higher") * (ns1 - ns0) / (tsc1 - tsc0)
    print(
        f"path=unwired_admit_new_and_release samples={args.samples} timer=unserialized_rdtsc "
        f"p50_ns={p50:.2f} p99_ns={p99:.2f} p99.99_ns={p9999:.2f} failures={failures}"
    )
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
