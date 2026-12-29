"""Taking over the broker's book on an operator's word: whose account the lots get, and fills that arrive meanwhile."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.services.system import HFTSystem
from tests.unit.test_auto_recovery import approve_broker_book
from tests.unit.test_proven_repair import ACC, TMF, TXF, World, _trading, world

__all__ = ["world"]
pytestmark = pytest.mark.asyncio


async def test_a_fill_during_the_approval_is_kept(world: World) -> None:
    await _trading(world)
    world.broker.positions[TMF] = 0
    approve_broker_book((TMF, 1, 0))
    coordinator = world.coordinator(repair=None)

    async def slow_approval(fn: Any, *args: Any) -> Any:
        result = await asyncio.to_thread(fn, *args)
        if result is True:
            await world.deliver(world.deal(TXF, "Buy", 1, 20000))
        return result

    coordinator._run_blocking = slow_approval
    result = await coordinator.run_attempt()

    assert not result.armed
    assert world.store.net_qty_for_symbol(TXF) == 1


async def test_adopted_lots_get_the_account_the_login_gave(world: World) -> None:
    await _trading(world)
    world.broker.positions[TXF] = 1
    approve_broker_book((TXF, 0, 1))
    coordinator = world.coordinator(repair=None)
    coordinator._account_id = "shioaji"
    system = HFTSystem.__new__(HFTSystem)
    system.auto_recovery = coordinator
    system.order_client = SimpleNamespace(get_default_account_id=lambda: ACC)
    system.registry = SimpleNamespace(broker_id="shioaji")
    assert system._bind_checkpoint_identity()

    assert (await world.attempt(coordinator)).armed
    lots = [lot for entries in coordinator._local_by_symbol().values() for lot in entries]
    assert {lot.symbol: lot.account_id for lot in lots} == {TMF: ACC, TXF: ACC}
