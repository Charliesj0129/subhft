from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.halt_canceller import cancel_all_live_orders
from hft_platform.risk.storm_guard import StormGuard


def _intent(side: Side, qty: int) -> OrderIntent:
    return OrderIntent(
        intent_id=1, strategy_id="s", symbol="X", intent_type=IntentType.NEW, side=side, price=10000, qty=qty
    )


@pytest.mark.parametrize("side,qty", [(Side.SELL, 15), (Side.BUY, -1)])
def test_reduce_only_rejects_crossing_zero_or_negative_quantity(side: Side, qty: int) -> None:
    guard = StormGuard(position_provider=lambda _symbol, _strategy: 10)
    guard.trigger_halt("test")
    assert guard.validate(_intent(side, qty)) == (False, "STORMGUARD_HALT")


@pytest.mark.parametrize(
    "position,side,qty,accepted",
    [(10, Side.SELL, 10, True), (-10, Side.BUY, 10, True), (-10, Side.BUY, 11, False), (10, Side.BUY, 1, False)],
)
def test_reduce_only_respects_position_and_quantity(position: int, side: Side, qty: int, accepted: bool) -> None:
    guard = StormGuard(position_provider=lambda _symbol, _strategy: position)
    guard.trigger_halt("test")
    assert guard.validate(_intent(side, qty))[0] is accepted


@pytest.mark.asyncio
async def test_halt_cancels_wait_for_full_queue_without_losing_orders() -> None:
    queue = asyncio.Queue(maxsize=1)
    await queue.put("occupied")
    adapter = SimpleNamespace(
        live_orders={"s:1": object(), "s:2": object()}, _live_orders_lock=asyncio.Lock(), order_queue=queue
    )
    task = asyncio.create_task(cancel_all_live_orders(adapter, SimpleNamespace(state=StormGuardState.HALT)))
    await asyncio.sleep(0)
    assert queue.get_nowait() == "occupied"
    first = await asyncio.wait_for(queue.get(), 1)
    second = await asyncio.wait_for(queue.get(), 1)
    assert await asyncio.wait_for(task, 1) == 2
    assert {first.intent.target_order_id, second.intent.target_order_id} == {"1", "2"}


@pytest.mark.asyncio
async def test_halt_cancel_deadline_starts_after_queue_backpressure(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1]
    monkeypatch.setattr("hft_platform.order.halt_canceller.timebase.now_ns", lambda: clock[0])
    queue = asyncio.Queue(maxsize=1)
    await queue.put("occupied")
    adapter = SimpleNamespace(live_orders={"s:1": object()}, _live_orders_lock=asyncio.Lock(), order_queue=queue)
    task = asyncio.create_task(cancel_all_live_orders(adapter, SimpleNamespace(state=StormGuardState.HALT)))
    await asyncio.sleep(0)
    clock[0] = 10_000_000_000
    assert queue.get_nowait() == "occupied"
    assert await asyncio.wait_for(task, 1) == 1
    command = queue.get_nowait()
    assert command.created_ns == clock[0]
    assert command.deadline_ns == clock[0] + 5_000_000_000


@pytest.mark.asyncio
async def test_order_drain_dispatches_cancel_from_order_queue() -> None:
    intent = _intent(Side.BUY, 1)
    intent.intent_type = IntentType.CANCEL
    command = OrderCommand(cmd_id=1, intent=intent, deadline_ns=0, storm_guard_state=StormGuardState.HALT)
    queue = asyncio.Queue()
    await queue.put(command)
    execute = AsyncMock()
    adapter = SimpleNamespace(
        order_queue=queue,
        _api_queue=asyncio.Queue(),
        _background_tasks=set(),
        _live_orders_lock=asyncio.Lock(),
        live_orders={},
        execute=execute,
        _halt_close_keys=set(),
        _drained_leaves=lambda cmd, _keep: cmd.intent.intent_type == IntentType.CANCEL,
    )
    await OrderAdapter.drain_and_cancel(adapter)
    await asyncio.gather(*adapter._background_tasks)
    execute.assert_awaited_once_with(command)


def test_kernel_halt_signal_is_one_way() -> None:
    import numpy as np

    from hft_platform.hotpath.unit08_halt import is_halted, raise_halt

    signal = np.zeros(1, dtype=np.int64)
    assert not is_halted(signal)
    raise_halt(signal)
    assert is_halted(signal)
    raise_halt(signal)
    assert is_halted(signal)
