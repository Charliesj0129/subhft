"""A deal that beats its own ``place_order`` answer must still finish its order.

THESHOW 2026-12-23 (SIM): 6 of 1,051 deals arrived 12-105 ms before
``place_order`` returned. No broker id was registered yet, so the fill reached
the router with a strategy but no order key and nothing finished the order. Its
Trade was then stored as live: two cancels were refused until the watch gave up
(OrderOutcomeUnresolved, critical), and all six were released by the TTL sweep,
which hands back a pending slot the fill had already freed.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.execution import PositionDelta
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec
from hft_platform.order.adapter import _PENDING_SENTINEL, OrderAdapter

_SID = "R47_MAKER_TMF"
_SYMBOL = "TMFJ6"


@pytest.fixture()
def adapter(tmp_path):
    cfg = tmp_path / "order.yaml"
    cfg.write_text("rate_limits: {shioaji_soft_cap: 180, shioaji_hard_cap: 250, window_seconds: 10}\n")
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as metrics,
        patch("hft_platform.order.adapter.LatencyRecorder"),
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as dlq,
    ):
        metrics.get.return_value = MagicMock()
        dlq.return_value = MagicMock(add=AsyncMock())
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange = MagicMock(return_value="TAIFEX")
        built = OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)
        built._broker_codec = ShioajiOrderCodec()
        built.metadata.order_params = MagicMock(return_value={})
        built.metadata.exchange = MagicMock(return_value="TAIFEX")
        built.metadata.product_type = MagicMock(return_value="")
        built.price_codec.descale = MagicMock(return_value=47000.0)
        built._order_id_map_persist_path = str(tmp_path / "order_id_map.jsonl")
        yield built


def _command(intent_id: int, qty: int = 1) -> OrderCommand:
    intent = OrderIntent(
        intent_id=intent_id,
        strategy_id=_SID,
        symbol=_SYMBOL,
        price=47000_0000,
        qty=qty,
        side=Side.BUY,
        intent_type=IntentType.NEW,
        tif=TIF.LIMIT,
    )
    return OrderCommand(
        cmd_id=intent_id,
        intent=intent,
        deadline_ns=time.monotonic_ns() + 5_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
    )


def _trade(ordno: str) -> dict:
    return {"order": {"id": f"id-{ordno}", "seqno": f"seq-{ordno}", "ordno": ordno}, "status": {"id": f"id-{ordno}"}}


def _deal(ordno: str, qty: int = 1) -> RawExecEvent:
    """What ``_on_exec`` queues for it: the strategy from the pending-fill index, no order key."""
    return RawExecEvent(
        topic="deal",
        data={
            "_resolved_strategy_id": _SID,
            "payload": {
                "code": _SYMBOL,
                "action": "Buy",
                "price": 47000.0,
                "quantity": qty,
                "seqno": f"seq-{ordno}",
                "ordno": ordno,
                "account_id": "acc1",
                "ts": time.time(),
            },
        },
        ingest_ts_ns=time.time_ns(),
    )


async def _dispatch(
    adapter: OrderAdapter, cmd: OrderCommand, trade: dict, early: list[RawExecEvent]
) -> ExecutionRouter:
    """Send ``cmd``; the router books the ``early`` deals while place_order is still running."""
    delta = PositionDelta("acc1", _SID, _SYMBOL, 1, 47000_0000, 0, 0, "FILL")
    store = MagicMock(spec=["on_fill", "positions"])
    store.on_fill.return_value = delta
    router = ExecutionRouter(
        bus=MagicMock(),
        raw_queue=asyncio.Queue(),
        order_id_map=adapter.order_id_map,
        position_store=store,
        terminal_handler=adapter.on_terminal_state,
    )
    router.set_fill_tracker(adapter)
    loop = asyncio.get_running_loop()
    booked = asyncio.Event()

    async def place(op, fn, *args, **kwargs):
        for raw in early:
            router.raw_queue.put_nowait(raw)
        await router.raw_queue.join()
        booked.set()
        return trade

    adapter._call_api = place
    task = loop.create_task(router.run())
    try:
        async with asyncio.timeout(5):
            assert await adapter._dispatch_to_api(cmd) is True
            await booked.wait()
    finally:
        router.running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert store.on_fill.call_count == len(early)
    return router


@pytest.mark.asyncio
async def test_an_order_filled_before_place_order_returned_is_not_live_afterwards(adapter):
    await _dispatch(adapter, _command(7), _trade("A0007"), [_deal("A0007")])

    key = f"{_SID}:7"
    assert key not in adapter.live_orders
    assert key not in adapter._live_order_intents
    assert key not in adapter._pending_order_keys
    assert adapter.filled_qty_for(key) == 1
    assert adapter.order_finished(key), "a later reject of a cancel must release nothing"


@pytest.mark.asyncio
async def test_the_sweep_does_not_hand_the_slot_back_a_second_time(adapter):
    sink: asyncio.Queue = asyncio.Queue()
    adapter.set_rejection_sink(sink)
    await _dispatch(adapter, _command(7), _trade("A0007"), [_deal("A0007")])
    adapter._live_orders_inserted_at = {k: float("-inf") for k in adapter._live_orders_inserted_at}
    adapter._live_orders_last_sweep_s = float("-inf")

    await adapter.sweep_stale_live_orders()

    assert sink.empty(), "the fill already freed the strategy's slot"


@pytest.mark.asyncio
async def test_a_deal_of_another_order_leaves_the_new_order_live(adapter):
    """The pending-fill index would name order 7 here; only the broker's number may."""
    trade = _trade("A0007")

    await _dispatch(adapter, _command(7), trade, [_deal("B9999")])

    key = f"{_SID}:7"
    assert adapter.live_orders[key] is trade
    assert adapter.filled_qty_for(key) == 0


@pytest.mark.asyncio
async def test_an_early_partial_fill_is_counted_and_the_rest_stays_live(adapter):
    trade = _trade("A0007")

    await _dispatch(adapter, _command(7, qty=2), trade, [_deal("A0007")])

    key = f"{_SID}:7"
    assert adapter.live_orders[key] is trade
    assert adapter.filled_qty_for(key) == 1
    assert await adapter.on_order_fill(key, 1) is True, "the second lot finishes it"


@pytest.mark.asyncio
async def test_the_early_fill_settles_the_admission_reservation(adapter):
    admission = MagicMock()
    admission.cmd_id_for.return_value = 7
    admission.applied.return_value = 0
    adapter._admission = admission
    adapter.note_unmatched_fill("A0007", 1)

    await adapter._register_broker_ids(f"{_SID}:7", _trade("A0007"))

    admission.fill_applied.assert_called_once_with(7, 1)


@pytest.mark.asyncio
async def test_a_kernel_order_filled_early_is_finished(adapter):
    cmd = _command(7)
    key = f"{_SID}:7"
    adapter.live_orders[key] = _PENDING_SENTINEL
    adapter._track_live_order_intent(key, cmd.intent, cmd.intent.side)
    adapter.note_unmatched_fill("A0007", 1)

    await adapter._register_kernel_send(cmd, _trade("A0007"))

    assert key not in adapter.live_orders
    assert adapter.order_finished(key)


@pytest.mark.asyncio
async def test_a_fill_whose_key_appears_while_it_is_applied_finishes_the_order(adapter):
    key = f"{_SID}:7"
    cmd = _command(7)
    adapter.live_orders[key] = _trade("A0007")
    adapter._track_live_order_intent(key, cmd.intent, cmd.intent.side)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), adapter.order_id_map, MagicMock(), MagicMock())
    router.set_fill_tracker(adapter)
    adapter.order_id_map["A0007"] = key

    await router._finish_filled_order(SimpleNamespace(client_order_id="", order_id="A0007", qty=1), None)

    assert key not in adapter.live_orders
    assert not adapter._early_fills


@pytest.mark.asyncio
async def test_a_fill_a_phantom_claimed_is_not_counted_a_second_time(adapter):
    """The phantom's claim enters the fill in the ledger; crediting it here too would
    make one lot of a two-lot order look like both, and leave the rest uncancelled."""
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), adapter.order_id_map, MagicMock(), MagicMock())
    router.set_fill_tracker(adapter)
    fill = SimpleNamespace(client_order_id="", order_id="A0007", qty=1)

    await router._finish_filled_order(fill, None, phantom_claimed=True)
    assert not adapter._early_fills

    await router._finish_filled_order(fill, None)
    assert adapter._early_fills["A0007"][1] == 1


def test_unmatched_fills_are_bounded_and_expire(adapter):
    adapter._cancel_inflight_max = 3
    for n in range(10):
        adapter.note_unmatched_fill(f"N{n}", 1)
    assert list(adapter._early_fills) == ["N7", "N8", "N9"]

    adapter._early_fills["N7"] = (float("-inf"), 1)
    adapter.note_unmatched_fill("N10", 1)
    adapter.note_unmatched_fill("", 1)

    assert list(adapter._early_fills) == ["N8", "N9", "N10"]
