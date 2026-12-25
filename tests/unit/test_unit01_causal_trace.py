"""Critical trace population, bounded handoff and causal routing regressions."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.diagnostics import trace as trace_module
from hft_platform.diagnostics.trace import DecisionTraceSampler
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.router import ExecutionRouter
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.risk.engine import RiskEngine
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.strategy.runner import StrategyRunner


def _records(directory: Path) -> list[dict]:
    return [json.loads(line) for path in directory.glob("*.jsonl") for line in path.read_text().splitlines()]


@pytest.fixture
def sampler(tmp_path, monkeypatch):
    instance = DecisionTraceSampler(True, 100, str(tmp_path / "traces"), 10_000_000)
    monkeypatch.setattr(trace_module, "_SAMPLER", instance)
    yield instance
    assert instance.close()


def _fill(**overrides) -> FillEvent:
    fields = dict(
        fill_id="synthetic-fill",
        account_id="synthetic",
        order_id="broker-1",
        strategy_id="unit01",
        symbol="2330",
        side=Side.BUY,
        qty=1,
        price=1_001_500,
        fee=0,
        tax=0,
        ingest_ts_ns=timebase.now_ns(),
        match_ts_ns=timebase.now_ns(),
        client_order_id="unit01:1",
    )
    fields.update(overrides)
    return FillEvent(**fields)


def test_gateway_trace_preserves_every_critical_id_default_sampling(tmp_path):
    """Also runs with the original sampler so the failure is a missing population."""
    instance = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000)
    gateway = GatewayService.__new__(GatewayService)
    gateway._trace_sampler = instance
    expected = {f"order-{i}" for i in range(100)}
    for trace_id in expected:
        gateway._emit_trace("gateway_dispatch", trace_id, {})
    for i in range(100):
        instance.emit(stage="market_event", trace_id=f"market-{i}", payload={})
    close = getattr(instance, "close", None)
    if close is not None:
        assert close()
    records = _records(tmp_path)
    assert {record["trace_id"] for record in records if record["stage"] == "gateway_dispatch"} == expected
    assert sum(record["stage"] == "market_event" for record in records) == 1


def test_trace_buffer_drops_newest_without_serialization_on_producer(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original = DecisionTraceSampler._write_record
    writer_threads = []

    def blocked_writer(self, **kwargs):
        writer_threads.append(threading.get_ident())
        entered.set()
        if not release.wait(timeout=5):
            raise RuntimeError("test failed to release trace writer")
        original(self, **kwargs)

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", blocked_writer)
    instance = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000, buffer_capacity=2)
    before = timebase.now_ns()
    try:
        instance.emit(stage="market_event", trace_id="0", payload={"price": 1_001_500})
        assert entered.wait(timeout=1)
        initial_drops = instance._drop_metric.labels(reason="full")._value.get()
        for i in range(1, 4):
            instance.emit(stage="market_event", trace_id=str(i), payload={"price": 1_001_500})
        after_enqueue = timebase.now_ns()
        assert instance.accepted_total == 3
        assert instance.dropped_total == 1
        assert instance._pending == 2
        assert not instance.flush(timeout=0)
        assert _records(tmp_path) == []
        assert all(thread_id != threading.get_ident() for thread_id in writer_threads)
    finally:
        release.set()
        assert instance.close()
    records = _records(tmp_path)
    assert [record["trace_id"] for record in records] == ["0", "1", "2"]
    assert all(before <= record["ts_ns"] <= after_enqueue for record in records)
    assert all(record["payload"]["price"] == 1_001_500 for record in records)
    assert instance.written_total == instance.completed_total == 3
    assert instance._drop_metric.labels(reason="full")._value.get() == initial_drops + 1


def test_trace_buffer_counts_contention_and_closed_drops(sampler):
    sampler.sample_every = 1
    with sampler._lock:
        sampler.emit(stage="market_event", trace_id="busy", payload={})
    assert sampler.dropped_total == 1
    assert sampler.accepted_total == 0
    assert sampler.close()
    sampler.emit_always(stage="risk_reject", trace_id="closed", payload={})
    assert sampler.dropped_total == 2
    assert sampler.accepted_total == 0


def test_trace_writer_counts_io_failure_and_reports_incomplete_drain(tmp_path, monkeypatch):
    def failed_write(self, **kwargs):
        raise OSError("synthetic disk failure")

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", failed_write)
    instance = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000)
    before = instance._error_metric._value.get()
    instance.emit_always(stage="execution_fill", trace_id="failure", payload={})
    assert not instance.flush()
    assert not instance.close()
    assert instance.write_errors_total == 1
    assert instance._error_metric._value.get() == before + 1
    assert instance.written_total == 0
    assert instance.completed_total == 1


@pytest.mark.parametrize("capacity,expected", [("invalid", 8192), ("0", 1), ("4", 4)])
def test_trace_buffer_capacity_uses_bounded_env_config(monkeypatch, tmp_path, capacity, expected):
    monkeypatch.setenv("HFT_DIAG_TRACE_BUFFER_CAPACITY", capacity)
    monkeypatch.setenv("HFT_DIAG_TRACE_ENABLED", "1")
    instance = DecisionTraceSampler.from_env()
    assert instance.buffer_capacity == expected
    assert len(instance._slots) == expected
    assert instance.close()


@pytest.fixture
def pipeline(tmp_path, monkeypatch, sampler):
    symbols = tmp_path / "symbols.yaml"
    symbols.write_text("symbols:\n  - code: '2330'\n    exchange: TSE\n    price_scale: 10000\n    tick_size: 0.01\n")
    monkeypatch.setenv("SYMBOLS_CONFIG", str(symbols))
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "orders.jsonl"))
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fills.jsonl"))
    monkeypatch.setenv("HFT_STRATEGY_METRICS_BATCH", "1")
    config = tmp_path / "config.yaml"
    config.write_text("{}\n")
    channel = LocalIntentChannel(maxsize=256, ttl_ms=0)
    guard = StormGuard()
    risk = RiskEngine(str(config), asyncio.Queue(), asyncio.Queue(), storm_guard=guard, position_provider=lambda *_: 0)
    broker = MagicMock()
    broker.mode = "simulation"
    broker.activate_ca = False
    broker.get_exchange.return_value = "TSE"
    codec = MagicMock()
    codec.encode_side.return_value = "Buy"
    codec.encode_tif.return_value = "ROD"
    codec.encode_price_type.return_value = "LMT"
    adapter = OrderAdapter(str(config), asyncio.Queue(), broker, broker_codec=codec)
    adapter.running = True
    adapter._call_api = AsyncMock(return_value=SimpleNamespace(status=SimpleNamespace(id="broker-1")))
    adapter._register_broker_ids = AsyncMock(return_value=True)
    adapter._audit_log_order = MagicMock()
    adapter._maybe_persist_order_id_map = MagicMock()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    gateway = GatewayService(
        channel, risk, adapter, ExposureStore(), IdempotencyStore(persist_enabled=False), guard, policy
    )
    runner = StrategyRunner(MagicMock(), channel, config_path=str(config))
    positions = PositionStore()
    position_facade = SimpleNamespace(
        positions=positions.positions,
        on_fill=positions.on_fill,
        on_fill_async=AsyncMock(side_effect=positions.on_fill),
    )
    execution = ExecutionRouter(
        MagicMock(),
        asyncio.Queue(),
        adapter.order_id_map,
        position_facade,
        adapter.on_terminal_state,
        cmd_trace_id_map=adapter._cmd_trace_id_map,
    )
    execution._maybe_persist_fill_dedup = MagicMock()
    return SimpleNamespace(
        runner=runner,
        risk=risk,
        gateway=gateway,
        adapter=adapter,
        execution=execution,
        channel=channel,
        guard=guard,
        sampler=sampler,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_order_trace_shares_generated_id_through_actual_dispatch_and_fill(pipeline, typed):
    p = pipeline
    p.runner._typed_intent_fastpath = typed

    class OneOrder:
        strategy_id = "unit01"
        symbols = {"2330"}
        enabled = True
        required_features = []
        required_feature_profile = None

        def handle_event(self, ctx, event):
            return [ctx.place_order(symbol="2330", side=Side.BUY, price=1_001_500, qty=1)]

    p.runner.register(OneOrder())
    await p.runner.process_event(("tick", "2330", 1_001_500, 1, 0, 0, 0, timebase.now_ns(), 0))
    envelope = await p.channel.receive_raw()
    assert isinstance(envelope, TypedIntentEnvelope if typed else IntentEnvelope)
    await p.gateway._process_envelope(envelope)
    command = p.adapter._api_queue.get_nowait()
    assert command.intent.trace_id
    assert command.deadline_ns > time.monotonic_ns()
    assert command.deadline_ns < 100_000_000_000_000_000
    assert await p.adapter._dispatch_to_api(command)
    fill = _fill(client_order_id=f"unit01:{command.intent.intent_id}")
    p.execution._trace_fill("execution_fill", fill)
    delta = p.execution.position_store.on_fill(fill)
    p.execution._trace_fill("execution_applied", fill)
    assert delta.net_qty == 1
    assert delta.avg_price == 1_001_500
    assert isinstance(delta.avg_price, int)
    assert p.sampler.flush()
    records = _records(Path(p.sampler.out_dir))
    stages = {
        "strategy_intent_submit",
        "risk_approve",
        "risk_command",
        "gateway_dispatch",
        "order_enqueue_api",
        "order_dispatch_start",
        "order_dispatch_ok",
        "execution_fill",
        "execution_applied",
    }
    critical = [record for record in records if record["stage"] in stages]
    assert {record["stage"] for record in critical} == stages
    assert {record["trace_id"] for record in critical} == {command.intent.trace_id}
    assert fill.trace_id == command.intent.trace_id
    assert p.sampler.dropped_total == p.sampler.write_errors_total == 0


@pytest.mark.asyncio
async def test_terminal_before_delayed_fill_retains_original_trace_with_bounded_history(pipeline):
    p = pipeline
    p.adapter._recently_terminal_max = 2
    for i in range(3):
        key = f"unit01:{i}"
        p.adapter.live_orders[key] = SimpleNamespace()
        p.adapter._cmd_trace_id_map[key] = f"trace-{i}"
        await p.adapter.on_terminal_state("unit01", str(i))
    assert len(p.adapter._recently_terminal_orders) == 2
    assert p.adapter._cmd_trace_id_map == {"unit01:1": "trace-1", "unit01:2": "trace-2"}
    fill = _fill(client_order_id="unit01:2")
    p.execution._trace_fill("execution_fill", fill)
    assert fill.trace_id == "trace-2"
    assert p.sampler.flush()
    record = _records(Path(p.sampler.out_dir))[-1]
    assert record["trace_id"] == "trace-2"
    assert record["payload"]["correlation"] == "linked"


def test_halt_entry_exit_traces_preserve_fail_closed_new_and_cancel_rules(sampler):
    guard = StormGuard()
    guard.trigger_halt("synthetic-test")
    new = OrderIntent(1, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1)
    cancel = OrderIntent(2, "unit01", "2330", IntentType.CANCEL, Side.BUY, 1_001_500, 1)
    assert guard.validate(new)[0] is False
    assert guard.validate(cancel)[0] is True
    with guard._state_lock:
        guard._transition(StormGuardState.NORMAL, "synthetic-manual-rearm")
    guard._emit_pending_transition()
    assert sampler.flush()
    records = [record for record in _records(Path(sampler.out_dir)) if record["stage"] == "halt_change"]
    assert len(records) == 2
    assert len({record["trace_id"] for record in records}) == 2
    assert [(record["payload"]["old_name"], record["payload"]["new_name"]) for record in records] == [
        ("NORMAL", "HALT"),
        ("HALT", "NORMAL"),
    ]
    assert all(record["payload"]["transition_ts_ns"] <= record["ts_ns"] for record in records)


def test_halt_transition_metrics_survive_trace_emit_failure_when_sampler_raises():
    """A failing trace emit must not abort the metric and audit steps of a HALT flush."""
    metrics = MagicMock()
    sampler = MagicMock()
    sampler.emit_always.side_effect = RuntimeError("synthetic trace failure")
    guard = StormGuard()
    guard.metrics = metrics
    guard._trace_sampler = sampler

    guard.trigger_halt("synthetic-test")

    assert guard.state == StormGuardState.HALT
    assert sampler.emit_always.call_count == 1
    metrics.stormguard_mode.labels.return_value.set.assert_called_once_with(int(StormGuardState.HALT))
    metrics.stormguard_escalations_total.labels.assert_called_once_with(to_state="HALT")
    assert guard._pending_transition_emit == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["main", "shutdown", "dlq", "recovery"])
async def test_fill_trace_uses_original_id_on_every_execution_path(pipeline, monkeypatch, tmp_path, path):
    p = pipeline
    p.adapter._cmd_trace_id_map["unit01:1"] = "original-trace"
    fill = _fill()
    router = p.execution
    router.normalizer.normalize_fill = lambda raw: fill
    router._wal_fallback_write = MagicMock()
    if path in {"dlq", "recovery"}:
        import hft_platform.execution.fill_dlq as dlq_module

        dlq = MagicMock()
        dlq.count = 1
        dlq.retry.return_value = ([fill], [])
        monkeypatch.setattr(dlq_module, "get_orphaned_fill_dlq", lambda: dlq)
        if path == "dlq":
            await router._retry_orphaned_fills()
        else:
            result = await router.recover_fill_gaps()
            assert result["resolved"] == 1
    elif path == "shutdown":
        router.raw_queue.put_nowait(RawExecEvent("deal", {}, timebase.now_ns()))
        assert await router.stop() == 1
    else:
        processed = asyncio.Event()

        def publish(events):
            router.running = False
            processed.set()

        router.bus.publish_many_nowait = publish
        router.raw_queue.put_nowait(RawExecEvent("deal", {}, timebase.now_ns()))
        router.running = True
        await asyncio.wait_for(router._run_router_loop(), timeout=1)
        assert processed.is_set()
    assert p.sampler.flush()
    records = [record for record in _records(Path(p.sampler.out_dir)) if record["stage"].startswith("execution_")]
    assert {record["trace_id"] for record in records} == {"original-trace"}
    assert "execution_applied" in {record["stage"] for record in records}
    assert all(record["payload"]["price"] == 1_001_500 for record in records)
    assert fill.trace_id == "original-trace"


def test_unmapped_fill_trace_reports_unresolved_correlation(sampler):
    router = ExecutionRouter.__new__(ExecutionRouter)
    router._trace_sampler = sampler
    router._cmd_trace_id_map = {}
    fill = _fill(client_order_id="unknown:1")
    router._trace_fill("execution_fill", fill)
    assert sampler.flush()
    record = _records(Path(sampler.out_dir))[-1]
    assert record["trace_id"].startswith("unresolved-fill:")
    assert record["payload"]["correlation"] == "unresolved"
    assert "account_id" not in record["payload"]


def test_trace_overflow_returns_while_prometheus_lock_is_held(sampler):
    sampler.sample_every = 1
    finished = threading.Event()

    def emit():
        sampler.emit(stage="market_event", trace_id="contended", payload={})
        finished.set()

    with sampler._lock, sampler._drop_metric._lock:
        producer = threading.Thread(target=emit)
        producer.start()
        assert finished.wait(timeout=1)
    producer.join(timeout=1)
    assert not producer.is_alive()
    assert sampler.dropped_total == 1
    assert sampler.accepted_total == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["DEDUP_CAPACITY", "DEDUP_IN_FLIGHT", "TTL_EXPIRED", "HALT"])
async def test_gateway_early_refusal_traces_every_decision(pipeline, reason):
    p = pipeline
    intent = OrderIntent(
        1,
        "unit01",
        "2330",
        IntentType.NEW,
        Side.BUY,
        1_001_500,
        1,
        trace_id="refused",
        idempotency_key="fresh",
    )
    if reason == "DEDUP_CAPACITY":
        p.gateway._dedup = IdempotencyStore(window_size=1, persist_enabled=False)
        p.gateway._dedup.check_or_reserve_protected("protected")
    elif reason == "DEDUP_IN_FLIGHT":
        p.gateway._dedup.check_or_reserve("fresh")
    elif reason == "TTL_EXPIRED":
        intent.timestamp_ns = timebase.now_ns() - 1_000_000
        intent.ttl_ns = 1
    else:
        p.guard.trigger_halt("synthetic-test")
    await p.gateway._process_envelope(IntentEnvelope(intent, timebase.now_ns(), "synthetic"))
    assert p.gateway._rejected == 1
    assert p.adapter._api_queue.empty()
    assert p.sampler.flush()
    records = [record for record in _records(Path(p.sampler.out_dir)) if record["stage"] == "gateway_reject"]
    assert len(records) == 1
    assert records[0]["trace_id"] == "refused"
    assert records[0]["payload"]["reason"]


def test_typed_order_command_emits_unsampled_risk_trace(pipeline):
    p = pipeline
    p.runner._typed_intent_fastpath = True
    p.runner._current_trace_id = "typed-command"
    frame = p.runner._intent_factory("unit01", "2330", Side.BUY, 1_001_500, 1, 0, IntentType.NEW)
    command = p.risk.create_typed_command_frame_from_typed_frame(frame)
    assert command[0] == "typed_order_cmd_v1"
    assert command[5][13] == "typed-command"
    assert p.sampler.flush()
    records = [record for record in _records(Path(p.sampler.out_dir)) if record["stage"] == "risk_command"]
    assert len(records) == 1
    assert records[0]["trace_id"] == "typed-command"
    assert records[0]["payload"]["cmd_id"] == command[1]


def test_sampler_preserves_all_critical_stages_at_default_sampling(tmp_path):
    instance = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000)
    stages = (
        "strategy_intent_submit",
        "risk_approve",
        "risk_reject",
        "risk_command",
        "gateway_dispatch",
        "order_dispatch_ok",
        "execution_fill",
        "halt_change",
    )
    expected = {(f"critical-{i}", stage) for i in range(100) for stage in stages}
    for trace_id, stage in sorted(expected):
        instance.emit(stage=stage, trace_id=trace_id, payload={})
    for i in range(100):
        instance.emit(stage="market_event", trace_id=f"market-{i}", payload={})
    close = getattr(instance, "close", None)
    if close is not None:
        assert close()
    records = _records(tmp_path)
    assert {(record["trace_id"], record["stage"]) for record in records if record["stage"] in stages} == expected
    assert sum(record["stage"] == "market_event" for record in records) == 1


def test_direct_safety_intent_assigns_one_trace_id_for_all_emitters(pipeline):
    p = pipeline
    intent = OrderIntent(1, "unit01", "2330", IntentType.CANCEL, Side.BUY, 1_001_500, 1)
    p.risk._emit_trace("risk_approve", intent, {})
    original_id = intent.trace_id
    command = p.risk.create_command(intent)
    p.gateway._emit_trace("gateway_dispatch", intent.trace_id, {"cmd_id": command.cmd_id})
    p.adapter._emit_trace("order_dispatch_ok", intent, {"cmd_id": command.cmd_id})
    assert original_id
    assert intent.trace_id == original_id
    assert p.sampler.flush()
    records = _records(Path(p.sampler.out_dir))
    assert len(records) == 4
    assert {record["trace_id"] for record in records} == {original_id}


def test_trace_close_obeys_timeout_with_blocked_metrics_and_is_idempotent(sampler):
    sampler.sample_every = 1
    with sampler._lock:
        sampler.emit(stage="market_event", trace_id="drop", payload={})
    with sampler._drop_metric._lock:
        assert not sampler.close(timeout=0.01)
    assert sampler.close()
    before = sampler._drop_metric.labels(reason="contention")._value.get()
    sampler.emit_always(stage="risk_reject", trace_id="closed", payload={})
    with sampler._drop_metric._lock:
        assert sampler.close(timeout=0)
    assert sampler._drop_metric.labels(reason="contention")._value.get() == before
    assert sampler.dropped_total == 2


def test_trace_writer_drains_published_slots_while_producer_lock_is_held(tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original = DecisionTraceSampler._write_record

    def pause_first_write(self, **kwargs):
        if kwargs["trace_id"] == "first":
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test failed to release writer")
        original(self, **kwargs)

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", pause_first_write)
    instance = DecisionTraceSampler(True, 100, str(tmp_path), 10_000_000, buffer_capacity=2)
    try:
        instance.emit_always(stage="risk_approve", trace_id="first", payload={})
        assert entered.wait(timeout=1)
        instance.emit_always(stage="risk_approve", trace_id="second", payload={})
        with instance._lock:
            release.set()
            assert instance.flush(timeout=1)
        assert instance.dropped_total == 0
    finally:
        release.set()
        assert instance.close()
    assert [record["trace_id"] for record in _records(tmp_path)] == ["first", "second"]


@pytest.mark.asyncio
async def test_disabled_trace_does_not_allocate_or_change_intents(pipeline, tmp_path):
    disabled = DecisionTraceSampler(False, 100, str(tmp_path), 10_000)
    for emitter in (pipeline.risk, pipeline.gateway, pipeline.adapter):
        emitter._trace_sampler = disabled
    intent = OrderIntent(1, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1)
    intent.timestamp_ns = timebase.now_ns() - 1_000_000
    intent.ttl_ns = 1
    await pipeline.gateway._process_envelope(IntentEnvelope(intent, timebase.now_ns(), "synthetic"))
    pipeline.risk._emit_trace("risk_reject", intent, {})
    pipeline.adapter._emit_trace("order_reject", intent, {})
    assert not intent.trace_id
    assert not disabled._slots
    assert disabled._worker is None
    assert disabled.close()


@pytest.mark.timeout(120)
@pytest.mark.parametrize("copies", [0, 1, 2])
def test_causal_probe_accepts_exactly_one_record_per_stage(monkeypatch, copies):
    from scripts.roadmap import unit01_causal_probe

    original = GatewayService._emit_trace

    def injected(self, stage, trace_id, payload):
        for _ in range(copies):
            original(self, stage, trace_id, payload)

    monkeypatch.setattr(GatewayService, "_emit_trace", injected)
    assert unit01_causal_probe.main() == (0 if copies == 1 else 1)


@pytest.mark.parametrize("collector", ["drop", "error"])
def test_trace_worker_survives_collector_failure(tmp_path, monkeypatch, collector):
    original = DecisionTraceSampler._write_record

    def write(self, **kwargs):
        if kwargs["trace_id"] == "bad":
            raise OSError("unavailable storage")
        original(self, **kwargs)

    monkeypatch.setattr(DecisionTraceSampler, "_write_record", write)
    instance = DecisionTraceSampler(True, 1, str(tmp_path), 10_000_000)
    broken = MagicMock()
    broken.inc.side_effect = RuntimeError("collector unavailable")
    broken.labels.side_effect = RuntimeError("collector unavailable")
    try:
        if collector == "drop":
            instance._drop_metric = broken
            with instance._lock:
                instance.emit(stage="market_event", trace_id="dropped", payload={})
        else:
            instance._error_metric = broken
            instance.emit(stage="fill", trace_id="bad", payload={})
        instance.emit(stage="fill", trace_id="good", payload={})
    finally:
        drained = instance.close()
    assert [r["trace_id"] for r in _records(tmp_path) if r["stage"] != "trace_gap"] == ["good"]
    assert instance.completed_total == instance.accepted_total
    assert drained is (collector == "drop")
    assert instance.write_errors_total == int(collector == "error")
    assert instance.dropped_total == int(collector == "drop")


@pytest.mark.parametrize("interval,expected", [(None, list(range(100))), ("100", [99])])
def test_enabled_trace_default_preserves_each_id_and_respects_explicit_sampling(
    tmp_path, monkeypatch, interval, expected
):
    monkeypatch.setenv("HFT_DIAG_TRACE_ENABLED", "1")
    monkeypatch.setenv("HFT_DIAG_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("HFT_DIAG_TRACE_BUFFER_CAPACITY", "128")
    if interval is None:
        monkeypatch.delenv("HFT_DIAG_TRACE_SAMPLE_EVERY", raising=False)
    else:
        monkeypatch.setenv("HFT_DIAG_TRACE_SAMPLE_EVERY", interval)
    sampler = DecisionTraceSampler.from_env()
    for index in range(100):
        sampler.emit(stage="noncritical", trace_id=str(index), payload={})
    assert sampler.close()
    assert [int(row["trace_id"]) for row in _records(tmp_path)] == expected


@pytest.mark.parametrize(
    "stages,expected",
    [
        (["noncritical", "risk_reject", "gateway_reject"], (0, 0)),
        (["noncritical", "risk_reject", "risk_reject"], (1, 1)),
        (["noncritical", "risk_reject", "gateway_reject", "unknown"], (0, 1)),
    ],
)
def test_probe_detects_missing_and_duplicate_records_across_files(tmp_path, stages, expected):
    from scripts.roadmap.unit01_trace_probe import compare

    for index, stage in enumerate(stages):
        (tmp_path / f"{index}.jsonl").write_text(json.dumps({"stage": stage, "trace_id": "unit01-0"}) + "\n")
    assert compare(tmp_path, 1) == expected


@pytest.mark.asyncio
async def test_recovery_refusal_traces_keyless_order(pipeline):
    p = pipeline
    p.gateway._dedup.load(start_session=True)
    intent = OrderIntent(1, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1)
    await p.gateway._process_envelope(IntentEnvelope(intent, timebase.now_ns(), "synthetic"))
    assert intent.trace_id
    assert p.adapter._api_queue.empty()
    assert p.sampler.flush()
    records = [r for r in _records(Path(p.sampler.out_dir)) if r["stage"] == "gateway_reject"]
    assert [(r["trace_id"], r["payload"]["reason"]) for r in records] == [(intent.trace_id, "DEDUP_CAPACITY")]


def test_trace_without_any_order_identity_stays_unresolved(pipeline):
    fill = _fill(order_id="", client_order_id="")
    pipeline.execution._trace_fill("execution_fill", fill)
    assert pipeline.sampler.flush()
    record = _records(Path(pipeline.sampler.out_dir))[-1]
    assert record["trace_id"].startswith("unresolved-fill:")
    assert record["payload"]["correlation"] == "unresolved"


@pytest.mark.asyncio
async def test_gateway_without_age_release_never_starts_expiry_worker(pipeline):
    service = pipeline.gateway
    service._exposure.ttl_release_enabled = False
    task = asyncio.create_task(service.run())
    try:
        await asyncio.sleep(0)
        assert service.running
        assert service._exposure_expiry_task is None
    finally:
        task.cancel()
        await task
    assert not service.running


def test_keyless_order_release_checks_owner_and_operation(pipeline):
    from dataclasses import replace

    from hft_platform.gateway.exposure import ExposureKey, order_key_for

    service = pipeline.gateway
    intent = OrderIntent(1, "unit01", "2330", IntentType.NEW, Side.BUY, 100, 2)
    key = ExposureKey.from_intent(intent)
    owner = SimpleNamespace(intent=intent)
    store = service._exposure
    assert store.check_and_update(key, intent, order_key=order_key_for(intent))[0]
    store.bind_order_command(order_key_for(intent), owner)
    store.release_exposure(key, replace(intent))
    assert store.get_global_notional() == 200
    service._release_retired_exposure(SimpleNamespace(intent=replace(intent, intent_type=IntentType.CANCEL)))
    assert store.get_global_notional() == 200
    service._release_retired_exposure(owner)
    assert store.get_global_notional() == 0


@pytest.mark.asyncio
async def test_typed_admission_refusal_releases_only_current_exposure(pipeline):
    p = pipeline
    p.runner._typed_intent_fastpath = True
    frame = p.runner._intent_factory("unit01", "2330", Side.BUY, 1_001_500, 1, 0, IntentType.NEW, trace_id="held")
    frame = (*frame[:14], "reject-key", *frame[15:])
    p.gateway._admission = SimpleNamespace(admit=lambda cmd: (False, "LIMIT"))
    await p.gateway._process_envelope(TypedIntentEnvelope(frame, timebase.now_ns(), "typed"))
    assert p.gateway._exposure.get_global_notional() == 0
    assert p.adapter._api_queue.empty()
    record = p.gateway._dedup.check_or_reserve_protected("reject-key")
    assert record is not None
    assert record.approved is False
    assert record.reason_code == "LIMIT"


def test_dispatched_orders_leave_exactly_the_expected_records_under_one_id():
    """Typed and object intents, refused orders and repeated deals, through the real modules."""
    from scripts.roadmap import unit01_causal_probe

    report = unit01_causal_probe.dispatched_orders(orders=40)
    assert report["refused_orders"] == 8
    assert report["complete_chains"] == report["orders"] == 40
    assert report["recorded"] == report["expected_records"]
    assert report["unexpected"] == report["dropped"] == 0


class _RaisingSampler:
    enabled = True

    def emit_always(self, **_kwargs):
        raise RuntimeError("synthetic trace failure")


@pytest.mark.asyncio
async def test_trace_failure_changes_no_risk_order_or_execution_result(pipeline):
    from hft_platform.risk.engine import RiskDecision

    p = pipeline
    for owner in (p.gateway, p.risk, p.adapter, p.execution):
        owner._trace_sampler = _RaisingSampler()
    order = OrderIntent(7, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1, idempotency_key="k7")
    await p.gateway._process_envelope(IntentEnvelope(intent=order, enqueued_ns=0, ack_token="t"))
    command = p.adapter._api_queue.get_nowait()
    assert await p.adapter._dispatch_to_api(command)
    refused = p.risk.evaluate(OrderIntent(8, "unit01", "2330", IntentType.NEW, Side.BUY, 10**15, 1))
    assert isinstance(refused, RiskDecision) and not refused.approved
    p.execution._trace_order_status(RawExecEvent("order", {}, 1), SimpleNamespace(client_order_id="unit01:7"))
    p.execution._trace_deal(RawExecEvent("deal", {}, 1), _fill())
    p.execution._trace_deal(RawExecEvent("deal", {}, 1), None)


@pytest.mark.asyncio
async def test_order_status_joins_its_order_and_an_unreadable_callback_is_still_recorded(pipeline):
    p = pipeline
    p.adapter._cmd_trace_id_map["unit01:9"] = "trace-9"
    p.adapter.order_id_map["B9"] = "unit01:9"
    body = {"ordno": "B9", "seqno": "S9", "action": "Buy", "price": 100.15, "quantity": 1}
    readable = {"status": {"status": "Cancelled"}, "contract": {"code": "2330"}, "order": body}
    router = asyncio.create_task(p.execution._run_router_loop())
    for topic, data in (("order", readable), ("order", "unreadable"), ("deal", {"quantity": 0})):
        p.execution.raw_queue.put_nowait(RawExecEvent(topic, data, timebase.now_ns()))
    await p.execution.raw_queue.join()
    router.cancel()
    assert p.sampler.flush()
    records = [r for r in _records(Path(p.sampler.out_dir)) if r["stage"] in {"order_status", "fill"}]
    assert [(r["stage"], r["payload"]["correlation"]) for r in records] == [
        ("order_status", "linked"),
        ("order_status", "unresolved"),
        ("fill", "unresolved"),
    ]
    assert records[0]["trace_id"] == "trace-9"
    assert records[0]["payload"]["client_order_id"] == "unit01:9"
    assert len({r["trace_id"] for r in records}) == 3


@pytest.mark.asyncio
async def test_disabled_tracing_leaves_intents_and_the_sampler_untouched(pipeline, tmp_path):
    p = pipeline
    disabled = DecisionTraceSampler(False, 1, str(tmp_path / "off"), 1_000_000)
    for owner in (p.gateway, p.risk, p.adapter, p.execution):
        owner._trace_sampler = disabled
    order = OrderIntent(11, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1, idempotency_key="k11")
    await p.gateway._process_envelope(IntentEnvelope(intent=order, enqueued_ns=0, ack_token="t"))
    assert p.adapter._api_queue.get_nowait().intent.trace_id == ""
    assert disabled.accepted_total == 0
    assert not (tmp_path / "off").exists()


def test_dead_lettered_and_admission_refused_orders_are_traced(pipeline):
    p = pipeline
    order = OrderIntent(12, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1, trace_id="trace-12")
    command = p.risk.create_command(order)
    p.risk._send_dlq_rejection(command, "dlq_overflow_evicted")
    p.risk._admission = SimpleNamespace(admit=lambda cmd: (False, "PENDING_LIMIT"))
    assert not p.risk._admit_command(command, order, True)
    assert p.sampler.flush()
    reasons = {r["payload"].get("reason") for r in _records(Path(p.sampler.out_dir)) if r["stage"] == "risk_reject"}
    assert reasons == {"dlq_overflow_evicted", "PENDING_LIMIT"}


@pytest.mark.asyncio
async def test_a_status_callback_drained_at_shutdown_is_traced(pipeline):
    p = pipeline
    p.execution.raw_queue.put_nowait(RawExecEvent("order", "unreadable", timebase.now_ns()))
    assert await p.execution.stop() == 0
    assert p.sampler.flush()
    assert [r["stage"] for r in _records(Path(p.sampler.out_dir))] == ["order_status"]


@pytest.mark.asyncio
async def test_risk_loop_traces_the_arrival_of_an_intent(pipeline):
    p = pipeline
    order = OrderIntent(13, "unit01", "2330", IntentType.NEW, Side.BUY, 1_001_500, 1, trace_id="trace-13")
    p.risk.intent_queue.put_nowait(order)
    loop = asyncio.create_task(p.risk.run())
    await asyncio.wait_for(p.risk.intent_queue.join(), 5)
    loop.cancel()
    assert p.sampler.flush()
    arrivals = [r for r in _records(Path(p.sampler.out_dir)) if r["stage"] == "order_intent"]
    assert [(r["trace_id"], r["payload"]["intent_id"]) for r in arrivals] == [("trace-13", 13)]
