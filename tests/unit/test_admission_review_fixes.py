"""Review fixes for pending admission under HFT_PENDING_LEDGER=enforce.

P1: the gateway per-order exposure leaves with the admission reservation (fill, terminal, refusal, release).
P2a: a broker pool refusal after mark_sent retires the reservation instead of sticking forever.
P2b: a repeat NEW for a live order key cannot overwrite the by-order index and orphan the live reservation.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import hft_platform.execution.fill_dlq as fill_dlq_module
from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus, PositionDelta
from hft_platform.contracts.execution import Side as ExecSide
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    RiskDecision,
    Side,
    StormGuardState,
)
from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.broker_worker import BrokerPoolSaturated
from hft_platform.order.dispatch_outcome import DispatchOutcome
from hft_platform.risk import admission as adm

SYMBOL = "TMFK6"
STRATEGY = "S1"
PRICE = 10_000


def _intent(intent_id: int, qty: int = 2) -> OrderIntent:
    return OrderIntent(
        intent_id,
        STRATEGY,
        SYMBOL,
        IntentType.NEW,
        Side.BUY,
        PRICE,
        qty,
        TIF.LIMIT,
        idempotency_key=f"k{intent_id}",
    )


def _cmd(cmd_id: int, intent_id: int | None = None, qty: int = 2) -> OrderCommand:
    intent = _intent(cmd_id if intent_id is None else intent_id, qty)
    return OrderCommand(cmd_id=cmd_id, intent=intent, deadline_ns=2**62, storm_guard_state=StormGuardState.NORMAL)


def _shared(limit: int = 5, journal: Any = None) -> adm.SharedAdmission:
    return adm.SharedAdmission(
        account_provider=lambda: "acct",
        position_provider=lambda symbol, strategy: 0,
        limit_provider=lambda strategy: limit,
        reduce_only_provider=lambda strategy: False,
        journal=journal,
    )


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fill_dedup.jsonl"))
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as mm,
        patch("hft_platform.order.adapter.LatencyRecorder") as ml,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as md,
    ):
        mm.get.return_value = MagicMock()
        ml.get.return_value = MagicMock()
        md.return_value = MagicMock()
        yield


@pytest.fixture()
def tmp_config(tmp_path) -> str:
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    return str(cfg)


def test_repeat_new_for_a_live_order_key_is_refused_and_the_live_reservation_stays_reachable():
    shared = _shared()
    live = _cmd(1, intent_id=7)
    assert shared.admit(live) == (True, "OK")
    assert shared.admit(_cmd(2, intent_id=7)) == (False, adm.R_DUPLICATE)
    assert shared.cmd_id_for(f"{STRATEGY}:7") == 1
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)
    assert len(shared) == 1
    shared.mark_sent(1)
    shared.terminal_when_applied(1, 0)
    assert shared.cmd_id_for(f"{STRATEGY}:7") is None
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert len(shared) == 0


def test_order_key_is_admissible_again_after_the_live_command_retires():
    shared = _shared()
    assert shared.admit(_cmd(1, intent_id=7)) == (True, "OK")
    shared.terminal(1, 0)
    assert shared.admit(_cmd(2, intent_id=7)) == (True, "OK")
    assert shared.cmd_id_for(f"{STRATEGY}:7") == 2
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (2, 0)


@pytest.mark.parametrize("path", ["full_fill", "terminal", "terminal_when_applied", "release_unsent"])
def test_retire_hook_runs_once_per_retirement_whichever_path_retires(path):
    shared = _shared()
    retired: list[int] = []
    shared.set_retire_hook(lambda cmd: retired.append(cmd.cmd_id))
    cmd = _cmd(1)
    assert shared.admit(cmd) == (True, "OK")

    def retire() -> None:
        if path == "full_fill":
            shared.mark_sent(1)
            shared.fill_applied(1, 2)
        elif path == "terminal":
            shared.terminal(1, 0)
        elif path == "terminal_when_applied":
            shared.terminal_when_applied(1, 0)
        else:
            shared.release(cmd)

    retire()
    assert retired == [1]
    retire()
    shared.terminal(1, 0)
    shared.fill_applied(1, 2)
    shared.release(cmd)
    assert retired == [1]
    assert not shared.reserved(1)


def test_a_partial_fill_and_a_held_terminal_do_not_run_the_retire_hook():
    shared = _shared()
    retired: list[int] = []
    shared.set_retire_hook(lambda cmd: retired.append(cmd.cmd_id))
    shared.admit(_cmd(1))
    shared.mark_sent(1)
    shared.fill_applied(1, 1)
    assert shared.terminal_when_applied(1, 2) is False
    assert retired == []
    assert shared.reserved(1)
    shared.fill_applied(1, 2)
    assert retired == [1]


def test_retire_hook_failure_does_not_stop_the_retirement():
    shared = _shared()

    def broken(cmd: Any) -> None:
        raise RuntimeError("hook down")

    shared.set_retire_hook(broken)
    shared.admit(_cmd(1))
    shared.mark_sent(1)
    shared.terminal(1, 0)
    assert not shared.reserved(1)
    assert shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)


class _Gateway:
    """A GatewayService over a real ExposureStore and a stub order gate; one command per intent."""

    def __init__(self, execute: Any, enforce: bool = True, max_orders: int | None = None) -> None:
        self.shared = _shared() if enforce else None
        self.store = ExposureStore()
        self.cmds: list[OrderCommand] = []
        risk = MagicMock()
        risk.evaluate.side_effect = lambda intent: RiskDecision(approved=True, intent=intent, reason_code="OK")

        def create(intent: OrderIntent) -> OrderCommand:
            cmd = OrderCommand(
                cmd_id=1000 + len(self.cmds) + 1,
                intent=intent,
                deadline_ns=2**62,
                storm_guard_state=StormGuardState.NORMAL,
            )
            self.cmds.append(cmd)
            return cmd

        risk.create_command.side_effect = create

        async def gate(cmd: OrderCommand) -> Any:
            return await execute(self, cmd)

        adapter = MagicMock(spec=["execute", "running"])
        adapter.execute = AsyncMock(side_effect=gate)
        storm_guard = MagicMock()
        storm_guard.state = StormGuardState.NORMAL
        self.service = GatewayService(
            channel=LocalIntentChannel(maxsize=64, ttl_ms=0),
            risk_engine=risk,
            order_adapter=adapter,
            exposure_store=self.store,
            dedup_store=IdempotencyStore(persist_enabled=False),
            storm_guard=storm_guard,
            policy=GatewayPolicy(),
            admission=self.shared,
        )

    async def submit(self, intent_id: int) -> None:
        intent = _intent(intent_id)
        await self.service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), intent.idempotency_key))


@pytest.fixture()
def enforce(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")


@pytest.mark.asyncio
async def test_gate_exception_before_send_releases_the_gateway_exposure(enforce):
    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        raise RuntimeError("gate down")

    gw = _Gateway(execute)
    with pytest.raises(RuntimeError):
        await gw.submit(1)
    assert not gw.store.has_order("k1")
    assert gw.store.global_notional == 0
    assert not gw.shared.reserved(gw.cmds[0].cmd_id)
    assert gw.shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)


@pytest.mark.asyncio
async def test_gate_exception_after_send_keeps_the_exposure_until_the_terminal_retires_it(enforce):
    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        gw.shared.mark_sent(cmd.cmd_id)
        raise RuntimeError("gate down after send")

    gw = _Gateway(execute)
    with pytest.raises(RuntimeError):
        await gw.submit(1)
    cmd_id = gw.cmds[0].cmd_id
    assert gw.store.has_order("k1")
    assert gw.store.global_notional == PRICE * 2
    assert gw.shared.reserved(cmd_id)
    assert gw.shared.terminal_when_applied(cmd_id, 0) is True
    assert not gw.store.has_order("k1")
    assert gw.store.global_notional == 0


@pytest.mark.asyncio
async def test_gate_false_result_before_send_releases_the_gateway_exposure(enforce):
    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        return False

    gw = _Gateway(execute)
    await gw.submit(1)
    assert gw.service._rejected == 1
    assert not gw.store.has_order("k1")
    assert gw.store.global_notional == 0
    assert not gw.shared.reserved(gw.cmds[0].cmd_id)


@pytest.mark.asyncio
async def test_gate_false_result_after_send_keeps_the_exposure_until_a_fill_retires_it(enforce):
    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        gw.shared.mark_sent(cmd.cmd_id)
        return False

    gw = _Gateway(execute)
    await gw.submit(1)
    cmd_id = gw.cmds[0].cmd_id
    assert gw.store.has_order("k1")
    assert gw.shared.reserved(cmd_id)
    gw.shared.fill_applied(cmd_id, 1)
    assert gw.store.has_order("k1")
    gw.shared.fill_applied(cmd_id, 2)
    assert not gw.store.has_order("k1")
    assert gw.store.global_notional == 0


@pytest.mark.asyncio
async def test_gate_not_sent_outcome_releases_the_gateway_exposure_once(enforce):
    async def execute(gw: _Gateway, cmd: OrderCommand) -> DispatchOutcome:
        return DispatchOutcome.NOT_SENT

    gw = _Gateway(execute)
    await gw.submit(1)
    assert not gw.store.has_order("k1")
    assert gw.store.global_notional == 0
    assert not gw.shared.reserved(gw.cmds[0].cmd_id)


@pytest.mark.asyncio
async def test_off_mode_gate_refusal_keeps_the_gateway_exposure_for_the_ttl_sweep(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")

    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        return False

    gw = _Gateway(execute, enforce=False)
    await gw.submit(1)
    assert gw.store.ttl_release_enabled is True
    assert gw.store.has_order("k1")
    assert gw.store.global_notional == PRICE * 2
    gw.store._order_ts["k1"] = 0.0
    assert gw.store.expire_stale_orders(1.0) == 1
    assert not gw.store.has_order("k1")


@pytest.mark.asyncio
async def test_off_mode_gate_exception_keeps_the_gateway_exposure_for_the_ttl_sweep(monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "off")

    async def execute(gw: _Gateway, cmd: OrderCommand) -> bool:
        raise RuntimeError("gate down")

    gw = _Gateway(execute, enforce=False)
    with pytest.raises(RuntimeError):
        await gw.submit(1)
    assert gw.store.has_order("k1")
    assert gw.store.global_notional == PRICE * 2


def _fill(fill_id: str, qty: int, order_key: str) -> FillEvent:
    return FillEvent(
        fill_id=fill_id,
        account_id="acct",
        order_id="ORD1",
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        side=ExecSide.BUY,
        qty=qty,
        price=200_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=10_000,
        match_ts_ns=1_000 + len(fill_id),
        client_order_id=order_key,
    )


def _status(status: OrderStatus, filled: int, order_key: str, submitted: int = 2) -> OrderEvent:
    return OrderEvent(
        order_id="ORD1",
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        status=status,
        submitted_qty=submitted,
        filled_qty=filled,
        remaining_qty=max(0, submitted - filled),
        price=200_000_000,
        side=ExecSide.BUY,
        ingest_ts_ns=10_000,
        broker_ts_ns=9_000,
        client_order_id=order_key,
    )


def _position_store() -> MagicMock:
    delta = PositionDelta(
        account_id="acct",
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        net_qty=1,
        avg_price=200_000_000,
        realized_pnl=0,
        unrealized_pnl=0,
        delta_source="FILL",
    )
    store = MagicMock()
    store.positions = {}
    store.on_fill_async = AsyncMock(return_value=delta)
    store.on_fill = MagicMock(return_value=delta)
    return store


def _raw_for(item: Any) -> RawExecEvent:
    if isinstance(item, OrderEvent):
        remaining = max(0, item.submitted_qty - item.filled_qty)
        status_block = {"order_quantity": item.submitted_qty, "cancel_quantity": remaining}
        return RawExecEvent(topic="order", data={"status": status_block}, ingest_ts_ns=10_000)
    return RawExecEvent(topic="deal", data={}, ingest_ts_ns=10_000)


async def _drive(router: ExecutionRouter, *items: Any) -> None:
    fills = iter([item for item in items if isinstance(item, FillEvent)])
    orders = iter([item for item in items if isinstance(item, OrderEvent)])
    router.normalizer.normalize_fill = lambda raw: next(fills)
    router.normalizer.normalize_order = lambda raw: next(orders)
    for item in items:
        router.raw_queue.put_nowait(_raw_for(item))
    router.running = True
    task = asyncio.create_task(router._run_router_loop())
    await router.raw_queue.join()
    router.running = False
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.fixture()
def dlq(monkeypatch: pytest.MonkeyPatch, tmp_path) -> OrphanedFillDLQ:
    queue = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq.jsonl"))
    monkeypatch.setattr(fill_dlq_module, "_dlq", queue)
    return queue


class _Stack:
    """Enforce with the gateway on: GatewayService, real ExposureStore, SharedAdmission, OrderAdapter, router."""

    def __init__(self, tmp_config: str) -> None:
        self.shared = _shared()
        self.cmds: list[OrderCommand] = []
        client = MagicMock()
        client.get_exchange = MagicMock(return_value="TAIFEX")
        client.place_order = lambda **kwargs: SimpleNamespace(
            order=SimpleNamespace(id="X1", seqno="1", ordno="O1"), status=None
        )
        client.mode = "simulation"
        client.activate_ca = False
        self.adapter = OrderAdapter(
            config_path=tmp_config, order_queue=asyncio.Queue(maxsize=128), broker_client=client
        )
        codec = MagicMock()
        codec.encode_side.return_value = "Buy"
        codec.encode_tif.return_value = "ROD"
        codec.encode_price_type.return_value = "LMT"
        self.adapter._broker_codec = codec
        self.adapter._add_to_dlq = AsyncMock()
        self.adapter.set_rejection_sink(asyncio.Queue(maxsize=64))
        self.adapter.set_admission(self.shared)
        self.adapter.running = True
        self.store = ExposureStore()
        risk = MagicMock()
        risk.evaluate.side_effect = lambda intent: RiskDecision(approved=True, intent=intent, reason_code="OK")

        def create(intent: OrderIntent) -> OrderCommand:
            cmd = OrderCommand(
                cmd_id=1000 + len(self.cmds) + 1,
                intent=intent,
                deadline_ns=2**62,
                storm_guard_state=StormGuardState.NORMAL,
            )
            self.cmds.append(cmd)
            return cmd

        risk.create_command.side_effect = create
        storm_guard = MagicMock()
        storm_guard.state = StormGuardState.NORMAL
        self.service = GatewayService(
            channel=LocalIntentChannel(maxsize=64, ttl_ms=0),
            risk_engine=risk,
            order_adapter=self.adapter,
            exposure_store=self.store,
            dedup_store=IdempotencyStore(persist_enabled=False),
            storm_guard=storm_guard,
            policy=GatewayPolicy(),
            admission=self.shared,
        )
        self.router = ExecutionRouter(
            MagicMock(),
            asyncio.Queue(),
            {},
            _position_store(),
            MagicMock(),
            risk_engine=SimpleNamespace(admission=self.shared),
        )
        self.router.normalizer._resolve_strategy_id = lambda raw: STRATEGY

    async def dispatch(self, intent_id: int) -> OrderCommand:
        intent = _intent(intent_id)
        await self.service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), intent.idempotency_key))
        cmd = self.cmds[-1]
        while not self.adapter._api_queue.empty():
            self.adapter._api_queue.get_nowait()
        assert await self.adapter._dispatch_to_api(cmd) is True
        return cmd


@pytest.mark.asyncio
async def test_enforce_with_gateway_never_refuses_past_the_order_cap_when_orders_end_by_fill_or_cancel(
    monkeypatch, tmp_config
):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.setenv("HFT_EXPOSURE_MAX_ORDERS", "3")
    stack = _Stack(tmp_config)
    assert stack.store.ttl_release_enabled is False
    total = 10
    for intent_id in range(1, total + 1):
        order_key = f"{STRATEGY}:{intent_id}"
        cmd = await stack.dispatch(intent_id)
        assert stack.service._rejected == 0
        assert stack.store.has_order(f"k{intent_id}")
        assert stack.shared.reserved(cmd.cmd_id)
        ending = intent_id % 3
        if ending == 0:
            await _drive(stack.router, _fill(f"F{intent_id}a", 1, order_key), _fill(f"F{intent_id}b", 1, order_key))
        elif ending == 1:
            await _drive(stack.router, _status(OrderStatus.CANCELLED, 0, order_key))
        else:
            await _drive(
                stack.router,
                _fill(f"F{intent_id}a", 1, order_key),
                _status(OrderStatus.CANCELLED, 1, order_key),
            )
        assert not stack.shared.reserved(cmd.cmd_id)
    assert stack.service._dispatched == total
    assert stack.service._rejected == 0
    assert stack.store.global_notional == 0
    assert len(stack.store._order_notionals) == 0
    assert len(stack.shared) == 0
    assert stack.shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)


@pytest.mark.asyncio
async def test_enforce_with_gateway_refuses_only_while_the_cap_is_held_by_unfinished_orders(monkeypatch, tmp_config):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.setenv("HFT_EXPOSURE_MAX_ORDERS", "2")
    stack = _Stack(tmp_config)
    first = await stack.dispatch(1)
    await stack.dispatch(2)
    intent = _intent(3)
    await stack.service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), intent.idempotency_key))
    assert stack.service._rejected == 1
    assert not stack.store.has_order("k3")
    await _drive(stack.router, _status(OrderStatus.CANCELLED, 0, f"{STRATEGY}:1"))
    assert not stack.shared.reserved(first.cmd_id)
    await stack.dispatch(4)
    assert stack.store.has_order("k4")
    assert stack.service._rejected == 1


@pytest.mark.asyncio
async def test_pool_refusal_after_mark_sent_retires_the_reservation_once(tmp_config):
    stack = _Stack(tmp_config)
    records: list[str] = []
    stack.shared._journal = lambda record: records.append(record["op"])
    cmd = _cmd(1, qty=1)
    assert stack.shared.admit(cmd) == (True, "OK")

    def refuse(worker: Any, on_refused: Any, safety: bool = False) -> None:
        raise BrokerPoolSaturated("lane full")

    with patch.object(stack.adapter, "_get_broker_pool", return_value=SimpleNamespace(submit=refuse)):
        assert await stack.adapter._dispatch_to_api(cmd) is False
    assert records.count("mark_sent") == 1
    assert records.count("terminal") == 1
    assert records.count("reject_unsent") == 0
    assert not stack.shared.reserved(cmd.cmd_id)
    assert stack.shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert stack.shared.release(cmd) is False
    stack.adapter._admission_terminal_for_key(f"{STRATEGY}:{cmd.intent.intent_id}")
    assert records.count("terminal") == 1


@pytest.mark.asyncio
async def test_pool_refusal_through_the_gateway_gives_the_exposure_back(tmp_config, monkeypatch):
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    stack = _Stack(tmp_config)
    intent = _intent(1)
    await stack.service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), intent.idempotency_key))
    cmd = stack.cmds[0]
    assert stack.store.has_order("k1")

    def refuse(worker: Any, on_refused: Any, safety: bool = False) -> None:
        raise BrokerPoolSaturated("lane full")

    with patch.object(stack.adapter, "_get_broker_pool", return_value=SimpleNamespace(submit=refuse)):
        assert await stack.adapter._dispatch_to_api(cmd) is False
    assert not stack.shared.reserved(cmd.cmd_id)
    assert not stack.store.has_order("k1")
    assert stack.store.global_notional == 0
