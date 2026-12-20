"""GatewayService typed-frame pipeline: dedup commit/release routing, exposure unwind and feedback per exit."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, RiskDecision, Side, StormGuardState
from hft_platform.core import timebase
from hft_platform.gateway.channel import LocalIntentChannel, TypedIntentEnvelope, typed_frame_to_view
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.dispatch_outcome import DispatchOutcome

PRICE = 170_000_000
NOW_NS = 10_000_000_000


class _SpyDedup(IdempotencyStore):
    def __init__(self) -> None:
        super().__init__(window_size=64, persist_enabled=False)
        self.calls: list[tuple] = []

    def commit(self, key: str, approved: bool, reason_code: str, cmd_id: int) -> None:
        self.calls.append(("commit", key, approved, reason_code, cmd_id))
        super().commit(key, approved, reason_code, cmd_id)

    def commit_typed(self, key: str, approved: bool, reason_code: str, cmd_id: int) -> None:
        self.calls.append(("commit_typed", key, approved, reason_code, cmd_id))
        IdempotencyStore.commit(self, key, approved, reason_code, cmd_id)

    def release(self, key: str) -> None:
        self.calls.append(("release", key))
        super().release(key)

    def release_typed(self, key: str) -> None:
        self.calls.append(("release_typed", key))
        IdempotencyStore.release(self, key)


def _frame(
    intent_type: IntentType = IntentType.NEW,
    key: str = "k1",
    symbol: str = "TXFA6",
    target: str = "",
    timestamp_ns: int = 0,
    ttl_ns: int = 0,
) -> tuple:
    return (
        "typed_intent_v1",
        1,
        "s1",
        symbol,
        int(intent_type),
        int(Side.BUY),
        PRICE,
        1,
        int(TIF.LIMIT),
        target,
        timestamp_ns,
        0,
        "",
        "trace-1",
        key,
        ttl_ns,
        0,
        "LMT",
    )


def _build(
    *,
    dedup: _SpyDedup | None = None,
    exposure: ExposureStore | None = None,
    policy: GatewayPolicy | None = None,
    execute_result: object = True,
):
    risk = MagicMock()
    risk.typed_frame_view.side_effect = typed_frame_to_view
    command = SimpleNamespace(cmd_id=99)
    risk.create_command_from_typed_frame.return_value = command
    adapter = MagicMock()
    adapter.execute = AsyncMock(return_value=execute_result)
    sink: asyncio.Queue = asyncio.Queue(maxsize=16)
    svc = GatewayService(
        channel=LocalIntentChannel(maxsize=8, ttl_ms=0),
        risk_engine=risk,
        order_adapter=adapter,
        exposure_store=exposure if exposure is not None else ExposureStore(),
        dedup_store=dedup if dedup is not None else _SpyDedup(),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy if policy is not None else GatewayPolicy(),
        rejection_sink=sink,
    )
    svc._metrics_enabled = False
    svc._trace_sampler = None
    return svc, risk, adapter, sink


def _approve(risk: MagicMock, frame: tuple, approved: bool = True, reason: str = "OK") -> None:
    risk.evaluate_typed_frame.return_value = RiskDecision(approved, typed_frame_to_view(frame), reason)


def _drain(sink: asyncio.Queue) -> list:
    items = []
    while not sink.empty():
        items.append(sink.get_nowait())
    return items


@pytest.fixture(autouse=True)
def _no_startup_holdoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")


@pytest.fixture()
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(timebase, "now_ns", lambda: NOW_NS)
    return NOW_NS


@pytest.mark.asyncio
async def test_typed_ttl_expired_intent_commits_rejection_through_typed_api(frozen_clock):
    dedup = _SpyDedup()
    svc, risk, adapter, sink = _build(dedup=dedup)
    frame = _frame(timestamp_ns=NOW_NS - 2_000_000_000, ttl_ns=1_000_000_000)

    await svc._process_envelope(TypedIntentEnvelope(frame, NOW_NS, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "TTL_EXPIRED", 0)]
    assert dedup.check_or_reserve_protected("k1").approved is False
    assert svc._rejected == 1
    assert svc._dispatched == 0
    risk.evaluate_typed_frame.assert_not_called()
    adapter.execute.assert_not_awaited()
    assert [fb.reason_code for fb in _drain(sink)] == ["TTL_EXPIRED"]


@pytest.mark.asyncio
async def test_typed_intent_within_ttl_continues_to_dispatch(frozen_clock):
    dedup = _SpyDedup()
    svc, risk, adapter, sink = _build(dedup=dedup)
    frame = _frame(timestamp_ns=NOW_NS - 1_000_000, ttl_ns=1_000_000_000)
    _approve(risk, frame)

    await svc._process_envelope(TypedIntentEnvelope(frame, NOW_NS, "k1"))

    adapter.execute.assert_awaited_once()
    assert svc._dispatched == 1
    assert svc._rejected == 0
    assert dedup.calls == [("commit_typed", "k1", True, "OK", 99)]
    assert _drain(sink) == []


@pytest.mark.asyncio
async def test_typed_policy_rejection_commits_through_typed_api_and_reserves_no_exposure():
    dedup = _SpyDedup()
    exposure = ExposureStore()
    policy = GatewayPolicy()
    policy.set_halt()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure, policy=policy)
    frame = _frame()

    await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "HALT", 0)]
    assert exposure.get_global_notional() == 0
    assert svc._rejected == 1
    risk.evaluate_typed_frame.assert_not_called()
    adapter.execute.assert_not_awaited()
    assert [fb.reason_code for fb in _drain(sink)] == ["HALT"]


@pytest.mark.asyncio
async def test_typed_exposure_symbol_limit_commits_through_typed_api():
    dedup = _SpyDedup()
    exposure = ExposureStore(max_symbols=1)
    assert exposure.check_and_update_typed(
        ExposureKey("default", "other", "MXFA6"),
        intent_type=int(IntentType.NEW),
        price=PRICE,
        qty=1,
        order_key="held",
    ) == (True, "OK")
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure)
    frame = _frame(symbol="TXFA6")

    await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "EXPOSURE_SYMBOL_LIMIT", 0)]
    assert exposure.get_global_notional() == PRICE
    assert svc._rejected == 1
    risk.evaluate_typed_frame.assert_not_called()
    assert [fb.reason_code for fb in _drain(sink)] == ["EXPOSURE_SYMBOL_LIMIT"]


@pytest.mark.asyncio
async def test_typed_risk_rejection_commits_through_typed_api_and_releases_exposure():
    dedup = _SpyDedup()
    exposure = ExposureStore()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure)
    frame = _frame()
    _approve(risk, frame, approved=False, reason="PRICE_BAND")

    await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "PRICE_BAND", 0)]
    assert exposure.get_global_notional() == 0
    assert exposure.has_order("k1") is False
    assert svc._rejected == 1
    adapter.execute.assert_not_awaited()
    assert [fb.reason_code for fb in _drain(sink)] == ["PRICE_BAND"]


@pytest.mark.asyncio
async def test_typed_order_gate_refusal_commits_through_typed_api_and_releases_exposure():
    dedup = _SpyDedup()
    exposure = ExposureStore()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure, execute_result=DispatchOutcome.NOT_SENT)
    frame = _frame()
    _approve(risk, frame)

    await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "ORDER_GATE_REJECT", 0)]
    assert exposure.get_global_notional() == 0
    assert exposure.has_order("k1") is False
    assert svc._rejected == 1
    assert svc._dispatched == 0
    assert _drain(sink) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intent_type", [IntentType.CANCEL, IntentType.AMEND])
async def test_typed_non_new_risk_exception_releases_key_through_typed_api(intent_type):
    dedup = _SpyDedup()
    exposure = ExposureStore()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure)
    frame = _frame(intent_type=intent_type, key="k2", target="orig")
    risk.evaluate_typed_frame.side_effect = RuntimeError("risk blew up")

    with pytest.raises(RuntimeError, match="risk blew up"):
        await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k2"))

    assert dedup.calls == [("release_typed", "k2")]
    assert dedup.size() == 0
    assert exposure.get_global_notional() == 0
    assert _drain(sink) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intent_type", [IntentType.CANCEL, IntentType.AMEND])
async def test_typed_non_new_command_build_failure_releases_key_through_typed_api(intent_type):
    dedup = _SpyDedup()
    exposure = ExposureStore()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure)
    frame = _frame(intent_type=intent_type, key="k2", target="orig")
    _approve(risk, frame)
    risk.create_command_from_typed_frame.side_effect = RuntimeError("cannot build")

    with pytest.raises(RuntimeError, match="cannot build"):
        await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k2"))

    assert dedup.calls == [("release_typed", "k2")]
    assert dedup.size() == 0
    assert exposure.get_global_notional() == 0
    adapter.execute.assert_not_awaited()
    assert _drain(sink) == []


@pytest.mark.asyncio
async def test_typed_new_command_build_failure_commits_rejection_not_release():
    dedup = _SpyDedup()
    exposure = ExposureStore()
    svc, risk, adapter, sink = _build(dedup=dedup, exposure=exposure)
    frame = _frame()
    _approve(risk, frame)
    risk.create_command_from_typed_frame.side_effect = RuntimeError("cannot build")

    with pytest.raises(RuntimeError, match="cannot build"):
        await svc._process_envelope(TypedIntentEnvelope(frame, 0, "k1"))

    assert dedup.calls == [("commit_typed", "k1", False, "command_build_failed", 0)]
    assert exposure.get_global_notional() == 0
    assert [fb.reason_code for fb in _drain(sink)] == ["command_build_failed"]
