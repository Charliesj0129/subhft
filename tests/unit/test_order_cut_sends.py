"""What is left of an order when its send is cut off or refused at the last step, and who waits for whom."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from hft_platform.contracts.strategy import IntentType, Side, StormGuardState
from hft_platform.ops.position_flattener import PositionFlattener
from hft_platform.order.adapter import _ADMISSION_REFUSED, OrderAdapter
from tests.unit.test_order_exit_invariants import SYMBOL, _adapter, _cmd, _rest, config

__all__ = ["config"]


async def _until(ready: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not ready():
            await asyncio.sleep(0.001)


def _waiting_send(adapter: OrderAdapter) -> asyncio.Task[Any]:
    """A close that waits for a free broker call."""
    adapter._api_semaphore = asyncio.Semaphore(0)
    intent = _cmd(IntentType.FORCE_FLAT, Side.SELL, 1).intent
    return asyncio.create_task(
        OrderAdapter._call_api(adapter, "place_order", adapter.client.place_order, intent=intent)
    )


@pytest.mark.asyncio
async def test_a_close_cut_off_at_the_broker_counts_as_unconfirmed(config) -> None:
    async def hang(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
    adapter._call_api = AsyncMock(side_effect=hang)
    adapter.running = True
    worker = asyncio.create_task(adapter._api_worker())
    await adapter.execute(_cmd(IntentType.FORCE_FLAT, Side.SELL, 1))
    await _until(lambda: adapter._call_api.await_count)
    worker.cancel()  # As HALT does.
    await asyncio.gather(worker, return_exceptions=True)
    adapter.running = False
    assert "A:1" not in adapter.live_orders
    assert adapter._phantom_record_count() == 1
    assert adapter._pending_close_qty(SYMBOL, Side.SELL) == 1

    # The first may still trade: a second one would turn the position around.
    await adapter.execute(_cmd(IntentType.FORCE_FLAT, Side.SELL, 1, "k2", 2))
    assert adapter._call_api.await_count == 1


@pytest.mark.asyncio
async def test_a_send_cut_off_before_the_broker_was_asked_is_known_as_unsent(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
    sending = _waiting_send(adapter)
    await _until(lambda: adapter._api_semaphore._waiters)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)
    assert "A:1" in adapter._unsent_orders
    assert not adapter.client.place_order.called


@pytest.mark.asyncio
async def test_a_position_conflict_stops_a_close_that_waits_for_a_free_call(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 1})
    sending = _waiting_send(adapter)
    await _until(lambda: adapter._api_semaphore._waiters)
    adapter._storm_guard.set_position_conflict("test", True)
    adapter._api_semaphore.release()
    assert await sending is _ADMISSION_REFUSED
    assert not adapter.client.place_order.called


@pytest.mark.asyncio
async def test_a_flatten_does_not_report_success_while_a_reported_fill_is_missing(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {"A": 0})
    key = _rest(adapter, 7, Side.BUY, 1)
    adapter.expect_fills(key, 1)
    await adapter.on_terminal_state("A", "7")
    assert await adapter.cancel_all_for_symbols([SYMBOL], timeout_s=0.05) == 1

    full = adapter.cancel_all_for_symbols
    adapter.cancel_all_for_symbols = lambda symbols: full(symbols, timeout_s=0.05)  # type: ignore[method-assign]
    result = await PositionFlattener(adapter.position_store, adapter).flatten_track("futures_day", [SYMBOL])
    assert result.failed == 1


@pytest.mark.asyncio
async def test_saving_the_attribution_holds_the_map_only_while_it_is_copied(config) -> None:
    adapter = _adapter(config, StormGuardState.NORMAL, {})
    adapter.order_id_map.update({"T1": "A:1", "T2": "A:2"})
    free: list[bool] = []

    class Meta(dict):
        def get(self, key: str, default: Any = None) -> Any:
            def probe() -> None:
                got = adapter._order_id_map_lock.acquire(blocking=False)
                free.append(got)
                if got:
                    adapter._order_id_map_lock.release()

            thread = threading.Thread(target=probe)
            thread.start()
            thread.join()
            return super().get(key, default)

    adapter._get_order_id_meta = lambda: Meta()  # type: ignore[method-assign]
    adapter._persist_order_attribution()
    assert free == [True, True]
    assert {token: row[0] for token, row in adapter._attribution().items()} == {"T1": "A:1", "T2": "A:2"}
