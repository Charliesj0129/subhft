"""Measure producer latency for six real critical emitters, excluding drain.

The same probe runs against the original synchronous sampler and the buffered
sampler. This is a synthetic emitter benchmark, not tick-to-broker latency.
"""

import argparse
import json
import sys
import tempfile
from time import perf_counter_ns
from types import SimpleNamespace

import numpy as np

from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk.engine import RiskEngine
from hft_platform.strategy.runner import StrategyRunner


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=10000)
    args = parser.parse_args()
    samples = np.empty(args.samples, dtype=np.int64)
    with tempfile.TemporaryDirectory(prefix="unit01-latency-") as directory:
        sampler = DecisionTraceSampler(True, 100, directory, 100_000_000)
        runner = StrategyRunner.__new__(StrategyRunner)
        risk = RiskEngine.__new__(RiskEngine)
        gateway = GatewayService.__new__(GatewayService)
        adapter = OrderAdapter.__new__(OrderAdapter)
        for emitter in (runner, risk, gateway, adapter):
            emitter._trace_sampler = sampler
        intent = SimpleNamespace(trace_id="unit01-latency", strategy_id="unit01", symbol="synthetic", intent_type=0)
        flush = getattr(sampler, "flush", None)
        for i in range(args.samples):
            start = perf_counter_ns()
            runner._emit_trace_always("strategy_intent_submit", intent.trace_id, {})
            risk._emit_trace("risk_approve", intent, {})
            risk._emit_trace("risk_command", intent, {"cmd_id": i})
            gateway._emit_trace("gateway_dispatch", intent.trace_id, {"cmd_id": i})
            adapter._emit_trace("order_enqueue_api", intent, {"cmd_id": i})
            adapter._emit_trace("order_dispatch_ok", intent, {"cmd_id": i})
            samples[i] = perf_counter_ns() - start
            if flush is not None and i % 256 == 255:
                if not flush(timeout=10):
                    raise RuntimeError("trace drain timed out")
        close = getattr(sampler, "close", None)
        if close is not None and not close(timeout=10):
            raise RuntimeError("trace shutdown timed out")
        result = {
            "samples": args.samples,
            "emits_per_sample": 6,
            "producer_chain_ns": dict(
                zip(("p50", "p99", "p99_99"), np.percentile(samples, [50, 99, 99.99]).tolist(), strict=True)
            ),
            "mean_ns": float(samples.mean()),
            "dropped_total": getattr(sampler, "dropped_total", 0),
            "write_errors_total": getattr(sampler, "write_errors_total", 0),
            "accepted_total": getattr(sampler, "accepted_total", None),
            "written_total": getattr(sampler, "written_total", None),
        }
        sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
        return int(
            result["dropped_total"] != 0
            or result["write_errors_total"] != 0
            or (result["written_total"] is not None and result["written_total"] != args.samples * 6)
        )


if __name__ == "__main__":
    raise SystemExit(main())
