"""GatewayService lifecycle (run loop, expiry loop, shutdown) and dedup/exposure collaborators with partial APIs."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import hft_platform.gateway.service as service_module
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, RiskDecision, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, typed_frame_to_view
from hft_platform.gateway.dedup import IdempotencyRecord, IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService

PRICE = 170_000_000


class _BareChannel:
    def __init__(self, envelopes: list) -> None:
        self._pending = list(envelopes)
        self.task_done_calls = 0

    async def receive(self):
        return self._pending.pop(0)

    def task_done(self) -> None:
        self.task_done_calls += 1

    def qsize(self) -> int:
        return len(self._pending)

    def dlq_size(self) -> int:
        return 0


class _PersistSpyDedup(IdempotencyStore):
    def __init__(self) -> None:
        super().__init__(window_size=64, persist_enabled=False)
        self.persist_calls = 0

    def persist(self) -> None:
        self.persist_calls += 1


class _LegacyDedup:
    """Dedup collaborator that predates the protected/typed APIs."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def check_or_reserve(self, key: str) -> IdempotencyRecord | None:
        self.calls.append(("check_or_reserve", key))
        return None

    def commit(self, key: str, approved: bool, reason_code: str, cmd_id: int) -> None:
        self.calls.append(("commit", key, approved, reason_code, cmd_id))

    def release(self, key: str) -> None:
        self.calls.append(("release", key))

    def persist(self) -> None:
        self.calls.append(("persist",))


class _LegacyTypedDedup(_LegacyDedup):
    def check_or_reserve_typed(self, key: str) -> IdempotencyRecord | None:
        self.calls.append(("check_or_reserve_typed", key))
        return None

    def commit_typed(self, key: str, approved: bool, reason_code: str, cmd_id: int) -> None:
        self.calls.append(("commit_typed", key, approved, reason_code, cmd_id))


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


def _frame(key: str = "k1") -> tuple:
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


def _build(*, channel=None, dedup=None, exposure=None, leader_lease=None, sink=None):
    risk = MagicMock()
    risk.typed_frame_view.side_effect = typed_frame_to_view
    risk.evaluate.return_value = RiskDecision(True, _intent(), "OK")
    risk.evaluate_typed_frame.return_value = RiskDecision(True, typed_frame_to_view(_frame()), "OK")
    command = SimpleNamespace(cmd_id=99)
    risk.create_command.return_value = command
    risk.create_command_from_typed_frame.return_value = command
    adapter = MagicMock()
    adapter.execute = AsyncMock(return_value=True)
    svc = GatewayService(
        channel=channel if channel is not None else LocalIntentChannel(maxsize=8, ttl_ms=0),
        risk_engine=risk,
        order_adapter=adapter,
        exposure_store=exposure if exposure is not None else ExposureStore(),
        dedup_store=dedup if dedup is not None else IdempotencyStore(window_size=64, persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=GatewayPolicy(),
        leader_lease=leader_lease,
        rejection_sink=sink,
    )
    svc._metrics_enabled = False
    svc._trace_sampler = None
    return svc, risk, adapter


def _stop_after_one(svc: GatewayService) -> None:
    real = svc._process_envelope

    async def _once(envelope) -> None:
        try:
            await real(envelope)
        finally:
            svc.running = False

    svc._process_envelope = _once


@pytest.fixture(autouse=True)
def _no_startup_holdoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")


async def _run_expiry_loop(svc: GatewayService, monkeypatch: pytest.MonkeyPatch, iterations: int) -> list[float]:
    intervals: list[float] = []
    real_sleep = asyncio.sleep

    async def _fake_sleep(interval: float) -> None:
        intervals.append(interval)
        if len(intervals) >= iterations:
            svc.running = False
        await real_sleep(0)

    svc.running = True
    with monkeypatch.context() as scoped:
        scoped.setattr(asyncio, "sleep", _fake_sleep)
        await asyncio.wait_for(svc._exposure_expiry_loop(), timeout=5)
    return intervals


def test_service_accepts_channel_without_ttl_expiry_hook():
    channel = _BareChannel([])

    svc, _, _ = _build(channel=channel)

    assert svc._channel is channel
    assert not hasattr(channel, "set_on_ttl_expired")
    assert svc.running is False


@pytest.mark.asyncio
async def test_run_with_channel_lacking_raw_receive_and_ttl_hook_dispatches_then_persists_on_exit():
    dedup = _PersistSpyDedup()
    channel = _BareChannel([IntentEnvelope(intent=_intent("k1"), enqueued_ns=0, ack_token="k1")])
    svc, _, adapter = _build(channel=channel, dedup=dedup)
    _stop_after_one(svc)

    await asyncio.wait_for(svc.run(), timeout=5)

    adapter.execute.assert_awaited_once()
    assert svc._dispatched == 1
    assert channel.task_done_calls == 1
    assert svc.running is False
    assert svc._exposure_expiry_task is None
    assert dedup.persist_calls == 1


@pytest.mark.asyncio
async def test_run_exits_loop_when_processing_stops_service_and_persists_dedup_once():
    dedup = _PersistSpyDedup()
    channel = LocalIntentChannel(maxsize=8, ttl_ms=0)
    svc, _, adapter = _build(channel=channel, dedup=dedup)
    channel.submit_nowait(_intent("k1"))
    _stop_after_one(svc)

    await asyncio.wait_for(svc.run(), timeout=5)

    adapter.execute.assert_awaited_once()
    assert svc.running is False
    assert svc._exposure_expiry_task is None
    assert channel.qsize() == 0
    assert dedup.persist_calls == 1


@pytest.mark.asyncio
async def test_run_cancelled_during_first_lease_tick_still_releases_lease_and_persists():
    entered = threading.Event()
    gate = threading.Event()
    dedup = _PersistSpyDedup()

    class _BlockingLease:
        released = False

        def tick(self) -> bool:
            entered.set()
            gate.wait(5.0)
            return True

        def release(self) -> None:
            self.released = True

    lease = _BlockingLease()
    svc, _, adapter = _build(dedup=dedup, leader_lease=lease)
    task = asyncio.create_task(svc.run())
    try:
        assert await asyncio.to_thread(entered.wait, 5.0) is True
        task.cancel()
    finally:
        gate.set()

    await asyncio.wait_for(task, timeout=5)

    assert svc.running is False
    assert svc._exposure_expiry_task is None
    assert svc._leader_lease_task is None
    assert lease.released is True
    assert svc._leader_is_active is False
    assert dedup.persist_calls == 1
    adapter.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_expiry_loop_tolerates_exposure_store_without_expiry_support(
    monkeypatch: pytest.MonkeyPatch, module_log_sink
):
    monkeypatch.setenv("HFT_EXPOSURE_ORDER_TTL_S", "3")
    events = module_log_sink(service_module)
    svc, _, _ = _build(exposure=SimpleNamespace(global_notional=0))

    intervals = await _run_expiry_loop(svc, monkeypatch, iterations=2)

    assert intervals == [5.0, 5.0]
    assert [e for e in events if e["event"] in {"exposure_expiry_loop_error", "exposure_ttl_expired"}] == []


@pytest.mark.asyncio
async def test_expiry_loop_stays_quiet_when_nothing_expired(monkeypatch: pytest.MonkeyPatch, module_log_sink):
    monkeypatch.setenv("HFT_EXPOSURE_ORDER_TTL_S", "3")
    events = module_log_sink(service_module)
    exposure = MagicMock()
    exposure.expire_stale_orders.return_value = 0
    exposure.global_notional = 0
    svc, _, _ = _build(exposure=exposure)

    await _run_expiry_loop(svc, monkeypatch, iterations=2)

    assert [call.args for call in exposure.expire_stale_orders.call_args_list] == [(3.0,), (3.0,)]
    assert [e for e in events if e["event"] == "exposure_ttl_expired"] == []


@pytest.mark.asyncio
async def test_expiry_loop_logs_count_when_reservations_expired(monkeypatch: pytest.MonkeyPatch, module_log_sink):
    monkeypatch.setenv("HFT_EXPOSURE_ORDER_TTL_S", "3")
    events = module_log_sink(service_module)
    exposure = MagicMock()
    exposure.expire_stale_orders.side_effect = [2, 0]
    exposure.global_notional = 0
    svc, _, _ = _build(exposure=exposure)

    await _run_expiry_loop(svc, monkeypatch, iterations=2)

    expired = [e for e in events if e["event"] == "exposure_ttl_expired"]
    assert len(expired) == 1
    assert expired[0]["count"] == 2
    assert expired[0]["ttl_s"] == 3.0


@pytest.mark.asyncio
async def test_plain_envelope_uses_legacy_check_and_commit_when_dedup_lacks_protected_api():
    dedup = _LegacyDedup()
    svc, _, adapter = _build(dedup=dedup)

    await svc._process_envelope(IntentEnvelope(intent=_intent("k1"), enqueued_ns=0, ack_token="k1"))

    adapter.execute.assert_awaited_once()
    assert dedup.calls == [("check_or_reserve", "k1"), ("commit", "k1", True, "OK", 99)]


@pytest.mark.asyncio
async def test_typed_envelope_uses_typed_check_when_dedup_lacks_protected_api():
    dedup = _LegacyTypedDedup()
    svc, _, adapter = _build(dedup=dedup)

    await svc._process_envelope(TypedIntentEnvelope(_frame("k1"), 0, "k1"))

    adapter.execute.assert_awaited_once()
    assert dedup.calls == [("check_or_reserve_typed", "k1"), ("commit_typed", "k1", True, "OK", 99)]


@pytest.mark.asyncio
async def test_typed_envelope_falls_back_to_plain_check_when_dedup_has_no_typed_api():
    dedup = _LegacyDedup()
    svc, _, adapter = _build(dedup=dedup)

    await svc._process_envelope(TypedIntentEnvelope(_frame("k1"), 0, "k1"))

    adapter.execute.assert_awaited_once()
    assert dedup.calls == [("check_or_reserve", "k1"), ("commit", "k1", True, "OK", 99)]


class _AlreadyReservedExposure:
    global_notional = 0

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def check_and_update(self, key, intent, *, order_key: str = "", **kwargs) -> tuple[bool, str]:
        return False, self._reason


@pytest.mark.asyncio
async def test_exposure_refusal_for_already_reserved_order_sends_no_strategy_feedback():
    dedup = IdempotencyStore(window_size=64, persist_enabled=False)
    sink: asyncio.Queue = asyncio.Queue(maxsize=4)
    svc, risk, adapter = _build(dedup=dedup, exposure=_AlreadyReservedExposure("ORDER_ALREADY_RESERVED"), sink=sink)

    await svc._process_envelope(IntentEnvelope(intent=_intent("k1"), enqueued_ns=0, ack_token="k1"))

    assert sink.empty()
    assert svc._rejected == 1
    record = dedup.check_or_reserve_protected("k1")
    assert record.approved is False
    assert record.reason_code == "ORDER_ALREADY_RESERVED"
    risk.evaluate.assert_not_called()
    adapter.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_exposure_refusal_for_limit_breach_feeds_reason_back_to_strategy():
    dedup = IdempotencyStore(window_size=64, persist_enabled=False)
    sink: asyncio.Queue = asyncio.Queue(maxsize=4)
    svc, risk, adapter = _build(dedup=dedup, exposure=_AlreadyReservedExposure("GLOBAL_EXPOSURE_LIMIT"), sink=sink)

    await svc._process_envelope(IntentEnvelope(intent=_intent("k1"), enqueued_ns=0, ack_token="k1"))

    feedback = sink.get_nowait()
    assert sink.empty()
    assert feedback.reason_code == "GLOBAL_EXPOSURE_LIMIT"
    assert feedback.strategy_id == "s1"
    assert svc._rejected == 1
    risk.evaluate.assert_not_called()
