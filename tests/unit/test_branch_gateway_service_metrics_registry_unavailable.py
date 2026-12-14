"""GatewayService fails open on observability: a missing metrics registry never disturbs dispatch or feedback."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import hft_platform.gateway.service as service_module
import hft_platform.observability.metrics as metrics_module
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, RiskDecision, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService

PRICE = 170_000_000


def _intent(key: str = "k1") -> OrderIntent:
    return OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol="TXFA6",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=PRICE,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
    )


def _typed_new_frame(key: str) -> tuple:
    return (
        "typed_intent_v1",
        1,
        "s1",
        "TXFA6",
        int(IntentType.NEW),
        int(Side.BUY),
        PRICE,
        1,
        int(TIF.LIMIT),
        "",
        0,
        0,
        "",
        "trace-1",
        key,
        0,
        0,
        "LMT",
    )


@pytest.fixture(autouse=True)
def _no_startup_holdoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")


@pytest.fixture()
def no_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics_module.MetricsRegistry, "get", staticmethod(lambda: None))


def _build(sink: asyncio.Queue | None = None, dedup: IdempotencyStore | None = None):
    risk = MagicMock()
    risk.evaluate.return_value = RiskDecision(True, _intent(), "OK")
    risk.create_command.return_value = SimpleNamespace(cmd_id=99)
    adapter = MagicMock()
    adapter.execute = AsyncMock(return_value=True)
    svc = GatewayService(
        channel=LocalIntentChannel(maxsize=8, ttl_ms=0),
        risk_engine=risk,
        order_adapter=adapter,
        exposure_store=ExposureStore(),
        dedup_store=dedup if dedup is not None else IdempotencyStore(window_size=64, persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=GatewayPolicy(),
        rejection_sink=sink,
    )
    svc._trace_sampler = None
    svc._metrics_enabled = True
    svc._gateway_reject_sample_every = 1
    svc._gateway_latency_sample_every = 1
    svc._gateway_depth_sample_every = 1
    svc._gateway_dedup_sample_every = 1
    return svc, adapter


def _failures(events: list[dict]) -> list[dict]:
    return [e for e in events if e["event"] == "metrics_emit_failed"]


def test_reject_metric_is_skipped_quietly_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    svc, _ = _build()
    assert svc._metrics is None

    svc._emit_reject("RISK_PRICE_BAND")

    assert svc._gateway_reject_metric_cache == {}
    assert svc._metrics is None
    assert _failures(events) == []


def test_latency_metric_is_skipped_quietly_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    svc, _ = _build()

    svc._record_latency(time.perf_counter_ns())

    assert svc._gateway_dispatch_latency_metric is None
    assert svc._metrics is None
    assert _failures(events) == []


def test_depth_metric_is_skipped_quietly_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    svc, _ = _build()

    svc._update_channel_depth_metric()

    assert svc._gateway_depth_metric is None
    assert svc._gateway_dlq_metric is None
    assert svc._gateway_exposure_metric is None
    assert _failures(events) == []


def test_dedup_hit_metric_is_skipped_quietly_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    svc, _ = _build()

    svc._inc_dedup_hit_metric()

    assert svc._gateway_dedup_hits_metric is None
    assert svc._metrics is None
    assert _failures(events) == []


@pytest.mark.asyncio
async def test_dispatch_completes_and_commits_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    dedup = IdempotencyStore(window_size=64, persist_enabled=False)
    svc, adapter = _build(dedup=dedup)

    await svc._process_envelope(IntentEnvelope(intent=_intent("k1"), enqueued_ns=0, ack_token="k1"))

    adapter.execute.assert_awaited_once()
    assert svc._dispatched == 1
    assert dedup.check_or_reserve_protected("k1").approved is True
    assert _failures(events) == []


@pytest.mark.asyncio
async def test_rejection_feedback_overflow_drops_new_feedback_when_registry_unavailable(no_registry, module_log_sink):
    events = module_log_sink(service_module)
    sink: asyncio.Queue = asyncio.Queue(maxsize=1)
    sentinel = object()
    sink.put_nowait(sentinel)
    svc, _ = _build(sink=sink)

    svc._send_rejection_feedback(_intent("k1"), "RISK_PRICE_BAND")

    assert sink.qsize() == 1
    assert sink.get_nowait() is sentinel
    overflow = [e for e in events if e["event"] == "gateway_rejection_sink_overflow"]
    assert [e["reason"] for e in overflow] == ["RISK_PRICE_BAND"]


@pytest.mark.asyncio
async def test_channel_ttl_expiry_of_typed_new_survives_full_sink_when_registry_unavailable(
    no_registry, module_log_sink
):
    events = module_log_sink(service_module)
    sink: asyncio.Queue = asyncio.Queue(maxsize=1)
    sentinel = object()
    sink.put_nowait(sentinel)
    dedup = IdempotencyStore(window_size=64, persist_enabled=False)
    svc, _ = _build(sink=sink, dedup=dedup)

    svc._on_channel_ttl_expired(TypedIntentEnvelope(_typed_new_frame("k-expired"), 0, "k-expired"))

    assert sink.qsize() == 1
    assert sink.get_nowait() is sentinel
    record = dedup.check_or_reserve_protected("k-expired")
    assert record.approved is False
    assert record.reason_code == "CHANNEL_TTL_EXPIRED"
    overflow = [e for e in events if e["event"] == "gateway_rejection_sink_overflow"]
    assert [e["reason"] for e in overflow] == ["CHANNEL_TTL_EXPIRED"]
