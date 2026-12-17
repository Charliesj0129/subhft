"""Probe critical trace output against independent synthetic event populations.

Exercises real emitters, risk evaluation/command construction, fill correlation
and HALT transition emission. Gateway/adapter dispatch and broker I/O are not
executed here; integration regressions exercise the async routing separately.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.execution.router import ExecutionRouter
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.strategy.runner import StrategyRunner

ORDER_STAGES = frozenset(
    (
        "strategy_intent_submit",
        "risk_approve",
        "risk_command",
        "gateway_dispatch",
        "order_enqueue_api",
        "order_dispatch_start",
        "order_dispatch_ok",
        "execution_fill",
        "execution_applied",
    )
)


def probe(directory: Path, population_size: int = 100) -> dict:
    sampler = DecisionTraceSampler(True, 100, str(directory), 10_000_000)
    guard = StormGuard()
    guard._trace_sampler = sampler
    risk = RiskEngine.__new__(RiskEngine)
    risk._trace_sampler = sampler
    risk._config_generation = 0
    risk._config_reload_failed = False
    risk._fast_gate = None
    risk._greeks_validator = None
    risk._greeks_provider = None
    risk._position_provider = lambda *_: 0
    risk._pending_provider = None
    risk._config_state_lock = None
    risk.validators = []
    risk.storm_guard = guard
    risk._cmd_id_lock = None
    risk._monotonic_cmd_id = 0
    runner = StrategyRunner.__new__(StrategyRunner)
    runner._trace_sampler = sampler
    gateway = GatewayService.__new__(GatewayService)
    gateway._trace_sampler = sampler
    adapter = OrderAdapter.__new__(OrderAdapter)
    adapter._trace_sampler = sampler
    adapter._cmd_trace_id_map = {}
    execution = ExecutionRouter.__new__(ExecutionRouter)
    execution._trace_sampler = sampler
    execution._cmd_trace_id_map = adapter._cmd_trace_id_map
    population = {f"unit01-{i}" for i in range(population_size)}
    expected = {(trace_id, stage) for trace_id in population for stage in ORDER_STAGES}
    for i, trace_id in enumerate(sorted(population)):
        intent = OrderIntent(i, "unit01", "SYNTHETIC", IntentType.NEW, Side.BUY, 1_001_500, 1, trace_id=trace_id)
        runner._emit_trace_always("strategy_intent_submit", intent.trace_id, {"price": intent.price})
        decision = risk.evaluate(intent)
        if not decision.approved:
            raise RuntimeError(f"synthetic risk decision rejected: {decision.reason_code}")
        command = risk.create_command(intent)
        gateway._emit_trace("gateway_dispatch", intent.trace_id, {"cmd_id": command.cmd_id})
        for stage in ("order_enqueue_api", "order_dispatch_start", "order_dispatch_ok"):
            adapter._emit_trace(stage, intent, {"cmd_id": command.cmd_id})
        order_key = f"unit01:{i}"
        adapter._cmd_trace_id_map[order_key] = intent.trace_id
        fill = FillEvent(
            fill_id=f"synthetic-fill-{i}",
            account_id="synthetic",
            order_id=order_key,
            strategy_id="unit01",
            symbol="SYNTHETIC",
            side=Side.BUY,
            qty=1,
            price=intent.price,
            fee=0,
            tax=0,
            ingest_ts_ns=timebase.now_ns(),
            match_ts_ns=timebase.now_ns(),
            client_order_id=order_key,
        )
        execution._trace_fill("execution_fill", fill)
        execution._trace_fill("execution_applied", fill)
        reject_id = f"reject-{i}"
        expected.add((reject_id, "risk_reject"))
        risk._emit_trace("risk_reject", SimpleNamespace(trace_id=reject_id), {"reason": "synthetic"})
        for state in (StormGuardState.HALT, StormGuardState.NORMAL):
            with guard._state_lock:
                guard._transition(state, "synthetic-probe")
                expected.add((guard._pending_transition_emit[-1]["trace_id"], "halt_change"))
            guard._emit_pending_transition()
    for i in range(population_size):
        sampler.emit(stage="market_event", trace_id=f"market-{i}", payload={})
    closed = sampler.close(timeout=10)
    records = [json.loads(line) for path in directory.glob("*.jsonl") for line in path.read_text().splitlines()]
    critical = [(record["trace_id"], record["stage"]) for record in records if record["stage"] != "market_event"]
    actual = set(critical)
    complete_ids = {trace_id for trace_id in population if all((trace_id, stage) in actual for stage in ORDER_STAGES)}
    return {
        "order_ids": population_size,
        "expected_critical": len(expected),
        "recorded_critical": len(actual & expected),
        "duplicate_critical": len(critical) - len(actual),
        "missing_critical": len(expected - actual),
        "unexpected_critical": len(actual - expected),
        "complete_chains": len(complete_ids),
        "critical_completeness_pct": 100 * len(actual & expected) / len(expected),
        "causal_chain_pct": 100 * len(complete_ids) / population_size,
        "market_recorded": sum(record["stage"] == "market_event" for record in records),
        "market_expected": population_size // 100,
        "accepted_total": sampler.accepted_total,
        "written_total": sampler.written_total,
        "dropped_total": sampler.dropped_total,
        "write_errors_total": sampler.write_errors_total,
        "drained": closed,
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="unit01-trace-") as directory:
        result = probe(Path(directory))
    sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    return int(
        result["missing_critical"] != 0
        or result["unexpected_critical"] != 0
        or result["duplicate_critical"] != 0
        or result["expected_critical"] != (len(ORDER_STAGES) + 3) * result["order_ids"]
        or result["accepted_total"] != result["written_total"]
        or result["written_total"] != result["expected_critical"] + result["market_expected"]
        or result["complete_chains"] != result["order_ids"]
        or result["market_recorded"] != result["market_expected"]
        or result["dropped_total"] != 0
        or result["write_errors_total"] != 0
        or not result["drained"]
    )


if __name__ == "__main__":
    import logging

    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.ERROR))
    raise SystemExit(main())
