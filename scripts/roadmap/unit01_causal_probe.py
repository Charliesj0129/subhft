"""Probe critical trace output against independent synthetic event populations.

``probe`` calls the emitters directly. ``dispatched_orders`` runs whole orders
through the real strategy runner, gateway, risk engine, order adapter and execution
router with a broker double, typed and object intents in turn, including refused
orders and deals sent twice, and
compares the trace with the exact list of records each order must leave.

The failure cases then flood the sampler from several threads, break its storage
for a while, fill its critical lane, close it during an outage and kill a child
process. Each critical record must be in the file or in the loss counter. The
emitter inventory reads the source, so a stage that an order path emits without
declaring it critical fails the probe.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import CRITICAL_TRACE_STAGES, GAP_STAGE, OPEN_MARKER_PREFIX, DecisionTraceSampler
from hft_platform.execution.router import ExecutionRouter
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.strategy.runner import StrategyRunner

ORDER_STAGES = frozenset(
    (
        "strategy_intent_submit",
        "risk_check",
        "risk_approve",
        "risk_decision",
        "risk_command",
        "gateway_dispatch",
        "order_enqueue_api",
        "order_dispatch_start",
        "order_dispatch_ok",
        "execution_fill",
        "execution_applied",
    )
)

sys.path.insert(0, str(Path(__file__).resolve().parent))
SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "hft_platform"
TRACE_CALLS = frozenset({"_emit_trace", "_emit_trace_always", "_trace_fill", "_trace_unread", "emit_always"})
ORDER_PACKAGES = frozenset({"order", "gateway", "risk", "execution"})
STAGES_WITHOUT_EMITTER: frozenset[str] = frozenset()
REFUSED_STAGES = (
    "strategy_intent_submit",
    "order_intent",
    "risk_check",
    "risk_reject",
    "risk_decision",
    "gateway_reject",
)
FILLED_STAGES = (
    "strategy_intent_submit",
    "order_intent",
    "risk_check",
    "risk_approve",
    "risk_decision",
    "risk_command",
    "order_command",
    "order_enqueue_api",
    "gateway_dispatch",
    "order_dispatch_start",
    "order_dispatch_ok",
    "order_status",
    "fill",
    "execution_fill",
    "execution_applied",
)
REPEATED_DEAL_STAGES = ("fill", "execution_fill")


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


async def _dispatch(directory: Path, orders: int) -> dict[str, Counter[str]]:
    from unit01_metric_overhead import OrderRig

    rig = OrderRig(directory)
    expected: dict[str, Counter[str]] = {}
    for n in range(orders):
        refused, repeated = n % 5 == 4, n % 7 == 6
        rig.runner._typed_intent_fastpath = n % 2 == 0
        trace_id = await rig.order(refused=refused, repeated_deal=repeated)
        if not trace_id or trace_id in expected:
            raise RuntimeError("an order has no trace id of its own")
        stages = Counter(REFUSED_STAGES if refused else FILLED_STAGES)
        if repeated and not refused:
            stages.update(REPEATED_DEAL_STAGES)
        expected[trace_id] = stages
    rig.router_task.cancel()
    return expected


def dispatched_orders(orders: int = 2_000) -> dict:
    """Whole orders through the real modules: every expected record, no other, under one id from intent to position."""
    with tempfile.TemporaryDirectory(prefix="unit01-dispatch-") as directory:
        traces = Path(directory) / "traces"
        sampler = DecisionTraceSampler(True, 1, str(traces), 1_000_000_000)
        with patch.object(trace_module, "_SAMPLER", sampler), patch.dict(os.environ):
            expected = asyncio.run(_dispatch(Path(directory), orders))
        drained = sampler.close(timeout=60)
        rows = [json.loads(line) for path in traces.glob("*.jsonl") for line in path.open(encoding="utf-8")]
    actual: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        if row["stage"] in CRITICAL_TRACE_STAGES:
            actual[row["trace_id"]][row["stage"]] += 1
    wanted = sum(sum(stages.values()) for stages in expected.values())
    found = sum((expected[trace_id] & actual[trace_id]).total() for trace_id in expected)
    complete = sum(actual[trace_id] == stages for trace_id, stages in expected.items())
    return {
        "orders": orders,
        "refused_orders": sum(stages["risk_reject"] for stages in expected.values()),
        "expected_records": wanted,
        "recorded": found,
        "unexpected": sum(stages.total() for stages in actual.values()) - found,
        "complete_chains": complete,
        "completeness_pct": 100 * found / wanted,
        "causal_chain_pct": 100 * complete / orders,
        "dropped": sampler.dropped_total,
        "drained": drained,
    }


def emitter_inventory(root: Path = SOURCE_ROOT) -> dict:
    """Find every literal trace stage in the source and compare the order-bearing ones with the critical set."""
    sites: dict[str, list[str]] = {}
    always: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in TRACE_CALLS:
                continue
            stage = next((k.value for k in node.keywords if k.arg == "stage"), node.args[0] if node.args else None)
            if not isinstance(stage, ast.Constant) or not isinstance(stage.value, str):
                continue
            sites.setdefault(stage.value, []).append(f"{relative}:{node.lineno}")
            if node.func.attr != "_emit_trace" or relative.split("/")[0] in ORDER_PACKAGES:
                always.add(stage.value)
    return {
        "critical_sites": {stage: found for stage, found in sorted(sites.items()) if stage in CRITICAL_TRACE_STAGES},
        "sampled_stages": sorted(set(sites) - CRITICAL_TRACE_STAGES),
        "undeclared_critical": sorted(always - CRITICAL_TRACE_STAGES),
        "critical_without_emitter": sorted(CRITICAL_TRACE_STAGES - set(sites)),
    }


class _Storage:
    """Stand in for the trace writer's storage: closed holds each write, broken fails it."""

    def __init__(self) -> None:
        self.opened = threading.Event()
        self.opened.set()
        self.broken = False
        self._write = DecisionTraceSampler._write_record

    def write(self, sampler: DecisionTraceSampler, **kwargs) -> None:
        self.opened.wait()
        if self.broken:
            raise OSError("synthetic storage failure")
        self._write(sampler, **kwargs)


def _emit_orders(sampler: DecisionTraceSampler, prefix: str, count: int) -> None:
    gateway = GatewayService.__new__(GatewayService)
    risk = RiskEngine.__new__(RiskEngine)
    adapter = OrderAdapter.__new__(OrderAdapter)
    for emitter in (gateway, risk, adapter):
        emitter._trace_sampler = sampler
    for i in range(count):
        intent = OrderIntent(i, "unit01", "SYNTHETIC", IntentType.NEW, Side.BUY, 1, 1, trace_id=f"{prefix}-{i}")
        risk._emit_trace("risk_approve", intent, {})
        gateway._emit_trace("gateway_dispatch", intent.trace_id, {})
        adapter._emit_trace("order_dispatch_ok", intent, {})
        for _ in range(10):
            sampler.emit(stage="market_event", trace_id=intent.trace_id, payload={})


def _failure_case(
    population_size: int, steps: Callable[[DecisionTraceSampler, _Storage], None], critical_capacity: int
) -> dict:
    producers = 4
    storage = _Storage()

    def write(sampler: DecisionTraceSampler, **kwargs) -> None:
        storage.write(sampler, **kwargs)

    with (
        tempfile.TemporaryDirectory(prefix="unit01-loss-") as directory,
        patch.object(DecisionTraceSampler, "_write_record", write),
        patch.object(trace_module, "WRITER_ERROR_BACKOFF_S", 0.01),
    ):
        sampler = DecisionTraceSampler(
            True, 1, directory, 100_000_000, buffer_capacity=64, critical_capacity=critical_capacity
        )
        threads = [
            threading.Thread(target=_emit_orders, args=(sampler, f"p{n}", population_size)) for n in range(producers)
        ]
        steps(sampler, storage)
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        steps(sampler, storage)
        sampler.close(timeout=60)
        rows = [json.loads(line) for path in Path(directory).glob("*.jsonl") for line in path.open(encoding="utf-8")]
    critical = [(row["trace_id"], row["stage"]) for row in rows if row["stage"] in CRITICAL_TRACE_STAGES]
    emitted = producers * population_size * 3
    return {
        "emitted": emitted,
        "recorded": len(set(critical)),
        "duplicates": len(critical) - len(set(critical)),
        "lost": sampler.critical_lost_total,
        "uncounted": emitted - len(set(critical)) - sampler.critical_lost_total,
        "gap_in_file": any(row["stage"] == GAP_STAGE for row in rows),
        "ordinary_dropped": sampler.dropped_total - sum(list(sampler._critical_full.values())),
        "retries": sampler.write_retries_total,
    }


def failure_cases(population_size: int = 500) -> dict[str, dict]:
    """Run the producers while storage is slow, broken for a while, or broken until the end."""

    def toggle_gate(sampler: DecisionTraceSampler, storage: _Storage) -> None:
        if storage.opened.is_set():
            storage.opened.clear()
        else:
            storage.opened.set()

    def outage(sampler: DecisionTraceSampler, storage: _Storage) -> None:
        if storage.broken:
            deadline = time.monotonic() + 10
            while sampler.write_retries_total < 2 and time.monotonic() < deadline:
                time.sleep(0.001)
        storage.broken = not storage.broken

    def broken_for_good(sampler: DecisionTraceSampler, storage: _Storage) -> None:
        storage.broken = True

    roomy = 12 * population_size + 1
    return {
        "overload": _failure_case(population_size, toggle_gate, roomy),
        "writer_failure": _failure_case(population_size, outage, roomy),
        "lane_full": _failure_case(population_size, toggle_gate, population_size),
        "shutdown_failure": _failure_case(population_size, broken_for_good, roomy),
    }


def process_crash_case(records: int = 200) -> dict:
    """Kill a child right after it emits. The unwritten tail cannot be counted, but the next start must report it."""
    child = (
        "import os, sys\n"
        "from hft_platform.diagnostics.trace import DecisionTraceSampler\n"
        "sampler = DecisionTraceSampler(True, 1, sys.argv[1], 100_000_000)\n"
        "sampler.emit_always(stage='fill', trace_id='warm', payload={})\n"
        "assert sampler.flush()\n"
        "for i in range(int(sys.argv[2])):\n"
        "    sampler.emit_always(stage='fill', trace_id=str(i), payload={})\n"
        "os._exit(9)\n"
    )
    with tempfile.TemporaryDirectory(prefix="unit01-crash-") as directory:
        subprocess.run([sys.executable, "-c", child, directory, str(records)], timeout=60, check=False)
        marked = len(list(Path(directory).glob(f"{OPEN_MARKER_PREFIX}*")))
        sampler = DecisionTraceSampler(True, 1, directory, 100_000_000)
        sampler.close(timeout=10)
        rows = [json.loads(line) for path in Path(directory).glob("*.jsonl") for line in path.open(encoding="utf-8")]
    recorded = sum(row["stage"] == "fill" for row in rows) - 1
    reported = any(row["stage"] == GAP_STAGE and "unclean_shutdown" in row["payload"]["lost"] for row in rows)
    return {"emitted": records, "unwritten": records - recorded, "marked": marked, "reported": reported}


def failure_problems(cases: dict[str, dict], crash: dict, inventory: dict) -> list[str]:
    problems = [f"{name}: uncounted loss" for name, case in cases.items() if case["uncounted"] != 0]
    problems += [f"{name}: duplicate records" for name, case in cases.items() if case["duplicates"] != 0]
    problems += [f"{name}: critical records lost" for name in ("overload", "writer_failure") if cases[name]["lost"]]
    if not cases["lane_full"]["gap_in_file"]:
        problems.append("lane_full: no gap record in the trace file")
    if not crash["reported"]:
        problems.append("process_crash: the next start did not report it")
    if inventory["undeclared_critical"]:
        problems.append(f"order path emits undeclared stages: {inventory['undeclared_critical']}")
    if inventory["critical_without_emitter"] != sorted(STAGES_WITHOUT_EMITTER):
        problems.append(f"critical stages without an emitter changed: {inventory['critical_without_emitter']}")
    return problems


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="unit01-trace-") as directory:
        result = probe(Path(directory))
    cases, crash, inventory = failure_cases(), process_crash_case(), emitter_inventory()
    problems = failure_problems(cases, crash, inventory)
    dispatched = dispatched_orders()
    if dispatched["complete_chains"] != dispatched["orders"] or dispatched["unexpected"] or not dispatched["drained"]:
        problems.append("dispatched_orders: a chain is incomplete or has an extra record")
    report = result | {
        "dispatched_orders": dispatched,
        "failure_cases": cases,
        "process_crash": crash,
        "emitter_sites": {stage: len(found) for stage, found in inventory["critical_sites"].items()},
        "critical_without_emitter": inventory["critical_without_emitter"],
        "problems": problems,
    }
    sys.stdout.write(json.dumps(report, sort_keys=True) + "\n")
    return int(
        bool(problems)
        or result["missing_critical"] != 0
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
