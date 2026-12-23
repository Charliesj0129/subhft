"""Reduce-only must count every close already sent before it lets another one out.

``live_orders`` holds the Trade ``place_order`` returned. The gate looked for
``contract_code`` / ``action`` / ``qty`` on it, which a Trade does not have
(``contract.code``, ``order.action``, ``order.quantity``), so the pending close
quantity was always 0 and a second close could turn +1 into -1. The older tests
missed it because they stored flat dicts.

Here the orders go through the real adapter, router, position store and degrade
controller. ``_trade`` may only carry attributes the installed SDK's classes have.
"""

from __future__ import annotations

import asyncio
import random
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.execution.router import ExecutionRouter
from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec
from hft_platform.ops.platform_degrade import PlatformDegradeController
from hft_platform.order.adapter import OrderAdapter

sj = pytest.importorskip("shioaji")
sdk = pytest.importorskip("shioaji._core")

_SID = "R47_MAKER_TMF"
_SYMBOL = "TMFA7"


def _shaped(cls: type, **values: Any) -> SimpleNamespace:
    """A stand-in limited to the attributes of an SDK class (which Python code cannot construct)."""
    unknown = set(values) - set(dir(cls))
    assert not unknown, (cls.__name__, unknown)
    return SimpleNamespace(**values)


def _trade(ordno: str, side: Side = Side.SELL, qty: int = 1, code: str = _SYMBOL) -> SimpleNamespace:
    action = sj.Action.Sell if side == Side.SELL else sj.Action.Buy
    return _shaped(
        sdk.Trade,
        contract=SimpleNamespace(code=code),
        order=_shaped(sdk.OrderResult, id=f"id{ordno}", seqno=f"s{ordno}", ordno=ordno, action=action, quantity=qty),
        status=_shaped(sdk.OrderStatusInfo, id=f"id{ordno}", order_quantity=qty, deal_quantity=0, cancel_quantity=0),
    )


class _Client:
    """A broker client that can list working orders, as the Shioaji gateway does."""

    mode = "simulation"
    activate_ca = False

    def __init__(self) -> None:
        self.working: list[Any] = []

    def get_exchange(self, symbol: str) -> str:
        return "TAIFEX"

    def place_order(self, **kwargs: Any) -> Any:
        raise AssertionError("the tests replace _call_api")

    def cancel_order(self, trade: Any, **kwargs: Any) -> Any:
        return trade

    def list_open_orders(self) -> list[Any]:
        return list(self.working)


class Rig:
    """The real order path from the gate to the position, with the broker call replaced."""

    def __init__(self, adapter: OrderAdapter, degrade: PlatformDegradeController, store: PositionStore) -> None:
        self.adapter = adapter
        self.degrade = degrade
        self.store = store
        self.router = ExecutionRouter(
            bus=MagicMock(),
            raw_queue=asyncio.Queue(),
            order_id_map=adapter.order_id_map,
            position_store=store,
            terminal_handler=adapter.on_terminal_state,
        )
        self.router.normalizer.order_id_resolver = adapter.order_id_resolver
        self.router.set_fill_tracker(adapter)
        self.sent: list[tuple[str, int]] = []
        self.answers: list[Any] = []
        self.feedback: list[Any] = []
        adapter._rejection_sink = SimpleNamespace(put_nowait=self.feedback.append)
        adapter._call_api = self._broker
        self._ids = iter(range(1, 1000))

    async def _broker(self, op: str, fn: Any, *args: Any, intent: OrderIntent, **kwargs: Any) -> Any:
        assert op == "place_order"
        self.sent.append((kwargs["action"], kwargs["qty"]))
        answer = self.answers.pop(0) if self.answers else _trade(f"T{intent.intent_id}", intent.side, intent.qty)
        return await answer() if callable(answer) else answer

    def command(self, side: Side = Side.SELL, qty: int = 1, **extra: Any) -> OrderCommand:
        number = next(self._ids)
        fields: dict[str, Any] = {"intent_type": IntentType.NEW, "tif": TIF.LIMIT, "price": 30_000_0000} | extra
        intent = OrderIntent(intent_id=number, strategy_id=_SID, symbol=_SYMBOL, side=side, qty=qty, **fields)
        return OrderCommand(number, intent, time.monotonic_ns() + 60_000_000_000, StormGuardState.NORMAL)

    async def send(self, side: Side = Side.SELL, qty: int = 1, **extra: Any) -> bool:
        """Gate, dispatch; True when the order went to the broker."""
        before = len(self.sent)
        await self.adapter.execute_with_outcome(self.command(side, qty, **extra))
        return len(self.sent) > before

    async def feed(self, *raws: RawExecEvent) -> None:
        for raw in raws:
            self.router.raw_queue.put_nowait(raw)
        task = asyncio.create_task(self.router.run())
        async with asyncio.timeout(5):
            await self.router.raw_queue.join()
        for _ in range(5):
            await asyncio.sleep(0)
        self.router.running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def deal(self, ordno: str, side: Side = Side.SELL, qty: int = 1) -> None:
        self._deals = getattr(self, "_deals", 0) + 1
        payload = {
            "code": _SYMBOL,
            "action": "Sell" if side == Side.SELL else "Buy",
            "price": 30_000.0,
            "quantity": qty,
            "seqno": f"d{self._deals}",
            "ordno": ordno,
            "account_id": "acc1",
            "ts": time.time() + self._deals,
        }
        await self.feed(
            RawExecEvent("deal", {"_resolved_strategy_id": _SID, "payload": payload}, ingest_ts_ns=time.time_ns())
        )

    async def cancelled(self, ordno: str, held: int = 1, cancelled: int = 1) -> None:
        quantities = {"order_quantity": held, "cancel_quantity": cancelled}
        await self._status(ordno, {"op_type": "Cancel", "op_code": "00", "op_msg": ""}, held, quantities)

    async def filled(self, ordno: str, held: int = 1) -> None:
        await self._status(ordno, {"op_type": "New", "op_code": "00", "op_msg": ""}, held, {"status": "Filled"})

    async def _status(self, ordno: str, operation: dict[str, str], held: int, status: dict[str, Any]) -> None:
        payload = {
            "operation": operation,
            "order": {"id": f"id{ordno}", "seqno": f"s{ordno}", "ordno": ordno, "action": "Sell", "quantity": held},
            "status": {"id": f"id{ordno}"} | status,
            "contract": {"code": _SYMBOL},
        }
        await self.feed(
            RawExecEvent("order", {"_resolved_strategy_id": _SID, "payload": payload}, ingest_ts_ns=time.time_ns())
        )

    async def listing(self, working: list[Any]) -> None:
        """One listing of the broker's working orders, asked for now."""
        self.adapter.client.working = working
        await self.adapter._settle_expired_phantoms(300.0)

    def net(self) -> int:
        return self.store.net_qty_for_symbol(_SYMBOL)

    def reference(self, broker: int) -> None:
        self.degrade.update_reference_positions(local_map={_SYMBOL: self.net()}, broker_map={_SYMBOL: broker})

    def reduce_only(self) -> None:
        self.degrade.enter_reduce_only(reason="reconciliation_drift")


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fills.jsonl"))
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
        adapter = OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(), broker_client=_Client())
        adapter._broker_codec = ShioajiOrderCodec()
        adapter.metadata = SimpleNamespace(
            exchange=lambda s: "TAIFEX", product_type=lambda s: "", order_params=lambda s: {}, price_scale=lambda s: 1
        )
        adapter.price_codec = SimpleNamespace(descale=lambda s, p: p / 10_000)
        store = PositionStore()
        degrade = PlatformDegradeController(metrics=MagicMock(), evidence_writer=MagicMock())
        adapter.position_store = store
        adapter.platform_degrade_controller = degrade
        yield Rig(adapter, degrade, store)


def _sell_intent(number: int) -> OrderIntent:
    return OrderIntent(
        intent_id=number,
        strategy_id=_SID,
        symbol=_SYMBOL,
        intent_type=IntentType.NEW,
        side=Side.SELL,
        price=30_000_0000,
        qty=1,
    )


async def _long(rig: Rig, lots: int) -> None:
    """Hold ``lots`` bought by the platform, known to both books."""
    await rig.deal("OPEN", Side.BUY, lots)
    assert rig.net() == lots
    rig.reference(lots)


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["known", "empty"])
@pytest.mark.parametrize("first_sent", ["before_reduce_only", "in_reduce_only"])
async def test_second_close_is_refused_while_the_first_is_working(rig, first_sent, reference):
    await _long(rig, 1)
    if reference == "empty":
        rig.degrade._reference_positions = {}
    if first_sent == "in_reduce_only":
        rig.reduce_only()
    assert await rig.send() is True
    rig.reduce_only()

    assert await rig.send() is False
    assert await rig.send() is False
    assert rig.sent == [("Sell", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_sent", ["before_reduce_only", "in_reduce_only"])
async def test_second_close_is_refused_after_the_first_filled_and_the_reference_is_stale(rig, first_sent):
    """Reconciliation has not run since the fill, so the reference still says 1."""
    await _long(rig, 1)
    if first_sent == "in_reduce_only":
        rig.reduce_only()
    assert await rig.send() is True
    rig.reduce_only()
    await rig.deal("T1")
    assert rig.net() == 0
    assert rig.degrade.reference_net_qty(_SYMBOL) == 1

    assert await rig.send() is False
    assert rig.net() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["known", "empty"])
async def test_second_close_is_refused_while_the_first_is_still_being_sent(rig, reference):
    await _long(rig, 1)
    if reference == "empty":
        rig.degrade._reference_positions = {}
    rig.reduce_only()
    answered = asyncio.Event()

    async def slow() -> Any:
        await answered.wait()
        return _trade("T1")

    rig.answers = [slow]
    first = asyncio.create_task(rig.adapter.execute_with_outcome(rig.command()))
    while not rig.sent:
        await asyncio.sleep(0)

    assert await rig.send() is False
    answered.set()
    assert await first is True
    assert await rig.send() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode_starts", ["before_the_gate", "while_queued"])
async def test_only_one_of_two_closes_queued_together_is_sent(rig, mode_starts):
    """Both pass the gate before either is registered; the dispatch asks again and gives the slot back."""
    await _long(rig, 1)
    if mode_starts == "before_the_gate":
        rig.reduce_only()
    rig.adapter.running = True
    commands = [rig.command(), rig.command()]
    assert [await rig.adapter.execute_with_outcome(c) for c in commands] == [True, True]
    rig.reduce_only()

    outcomes = [await rig.adapter._dispatch_to_api(rig.adapter._api_queue.get_nowait()) for _ in commands]

    assert outcomes == [True, False]
    assert rig.sent == [("Sell", 1)]
    assert [(f.intent_id, f.was_approved) for f in rig.feedback] == [(2, False)]


@pytest.mark.asyncio
async def test_opening_order_queued_before_reduce_only_is_not_sent(rig):
    rig.adapter.running = True
    assert await rig.adapter.execute_with_outcome(rig.command(Side.BUY)) is True
    rig.reduce_only()

    assert await rig.adapter._dispatch_to_api(rig.adapter._api_queue.get_nowait()) is False
    assert rig.sent == []


@pytest.mark.asyncio
async def test_timed_out_close_counts_until_it_is_known_not_to_exist(rig):
    await _long(rig, 1)
    rig.reduce_only()
    adapter = rig.adapter

    async def times_out() -> Any:
        with adapter._phantom_lock:
            adapter._register_phantom(adapter._live_order_intents[f"{_SID}:1"][0])
        return None

    rig.answers = [times_out]
    assert await rig.send() is True
    assert adapter.live_orders == {}
    assert await rig.send() is False

    adapter._release_unsent_phantom(_sell_intent(1))
    assert await rig.send() is True


@pytest.mark.asyncio
async def test_timed_out_close_whose_trade_comes_late_still_counts_once(rig):
    await _long(rig, 2)
    rig.reduce_only()
    adapter = rig.adapter
    adapter._cancel_bound_trade = AsyncMock(return_value="sent")
    with adapter._phantom_lock:
        adapter._register_phantom(_sell_intent(900))
    assert adapter._pending_close_qty(_SYMBOL, Side.SELL) == 1

    await adapter._bind_late_trade(_sell_intent(900), _trade("LATE"))

    assert adapter._pending_close_qty(_SYMBOL, Side.SELL) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [_SYMBOL, "TMFR1"])
async def test_trade_without_a_tracked_intent_is_read_with_the_sdk_layout(rig, code):
    """A Trade that comes after its slot was handed back is stored without an intent."""
    await _long(rig, 1)
    rig.reduce_only()
    adapter = rig.adapter
    adapter.set_alias_map({"TMFR1": _SYMBOL})
    adapter._cancel_bound_trade = AsyncMock(return_value="sent")

    await adapter._bind_late_trade(_sell_intent(900), _trade("LATE", code=code))

    assert f"{_SID}:900" in adapter.live_orders and f"{_SID}:900" not in adapter._live_order_intents
    assert adapter._pending_close_qty(_SYMBOL, Side.SELL) == 1
    assert adapter._pending_close_qty(_SYMBOL, Side.BUY) == 0
    assert adapter._pending_close_qty("TXFA7", Side.SELL) == 0
    assert await rig.send() is False


@pytest.mark.asyncio
async def test_untracked_trade_that_cannot_be_read_blocks_a_close(rig):
    await _long(rig, 3)
    rig.reduce_only()
    rig.adapter.live_orders[f"{_SID}:900"] = object()

    assert await rig.send() is False


@pytest.mark.asyncio
async def test_working_force_flat_counts_with_the_quantity_it_placed(rig):
    await _long(rig, 2)
    assert await rig.send(Side.SELL, 1, intent_type=IntentType.FORCE_FLAT, price=1) is True
    assert rig.sent == [("Sell", 2)]
    rig.reduce_only()

    assert rig.adapter._pending_close_qty(_SYMBOL, Side.SELL) == 2
    assert await rig.send() is False


@pytest.mark.asyncio
async def test_close_cleared_by_a_reconnect_still_counts(rig):
    await _long(rig, 1)
    assert await rig.send() is True
    rig.reduce_only()
    await rig.adapter.invalidate_live_orders(reason="reconnect")
    assert rig.adapter.live_orders == {}

    assert await rig.send() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["cancelled", "not_listed", "ttl"])
async def test_close_cleared_by_a_reconnect_is_released_once_it_ended(rig, ended_by):
    await _long(rig, 1)
    assert await rig.send() is True
    rig.reduce_only()
    adapter = rig.adapter
    await adapter.invalidate_live_orders(reason="reconnect")

    if ended_by == "cancelled":
        await rig.cancelled("T1")
    elif ended_by == "not_listed":
        await adapter.sweep_stale_live_orders()
        await adapter._phantom_lookup_task
        assert await rig.send() is False
        with patch("hft_platform.order.adapter._UNKNOWN_TERMINAL_GRACE_NS", 0):
            await rig.listing([])
    else:
        key, order = next(iter(adapter._unproven_orders.items()))
        adapter._unproven_orders[key] = order._replace(since=order.since - adapter._live_orders_ttl_s - 1)

    assert await rig.send() is True


@pytest.mark.asyncio
async def test_close_cleared_by_a_reconnect_stays_counted_while_the_broker_lists_it(rig):
    await _long(rig, 1)
    working = _trade("T1")
    rig.answers = [working]
    assert await rig.send() is True
    rig.reduce_only()
    adapter = rig.adapter
    await adapter.invalidate_live_orders(reason="reconnect")
    adapter.client.working = [working]

    await adapter.sweep_stale_live_orders()
    await adapter._phantom_lookup_task

    assert await rig.send() is False


@pytest.mark.asyncio
async def test_failed_listing_does_not_release_a_close_cleared_by_a_reconnect(rig):
    await _long(rig, 1)
    assert await rig.send() is True
    rig.reduce_only()
    adapter = rig.adapter
    await adapter.invalidate_live_orders(reason="reconnect")
    adapter._list_open_orders_once = AsyncMock(return_value=None)

    await adapter.sweep_stale_live_orders()
    await adapter._phantom_lookup_task

    assert await rig.send() is False


@pytest.mark.asyncio
async def test_listing_asked_for_before_the_reconnect_does_not_release_the_close(rig):
    await _long(rig, 1)
    assert await rig.send() is True
    rig.reduce_only()
    asked_at = time.monotonic()
    await rig.adapter.invalidate_live_orders(reason="reconnect")

    with patch("hft_platform.order.adapter._UNKNOWN_TERMINAL_GRACE_NS", 0):
        rig.adapter._settle_unproven_orders([], asked_at)
        assert await rig.send() is False

        await rig.listing([])
        assert await rig.send() is True


@pytest.mark.asyncio
async def test_close_that_filled_during_the_reconnect_counts_until_its_deal_arrives(rig):
    """The broker no longer lists it because it traded; the deal is still on its way."""
    await _long(rig, 1)
    assert await rig.send() is True
    rig.reduce_only()
    await rig.adapter.invalidate_live_orders(reason="reconnect")
    await rig.listing([])

    assert await rig.send() is False
    await rig.deal("T1")
    assert rig.net() == 0
    assert await rig.send() is False


@pytest.mark.asyncio
async def test_partly_filled_close_counts_only_what_is_left(rig):
    await _long(rig, 3)
    rig.reduce_only()
    assert await rig.send(qty=2) is True
    await rig.deal("T1", qty=1)
    assert rig.net() == 2
    assert rig.adapter._pending_close_qty(_SYMBOL, Side.SELL) == 1

    assert await rig.send(qty=2) is False
    assert await rig.send(qty=1) is True
    assert await rig.send(qty=1) is False


@pytest.mark.asyncio
async def test_filled_status_counts_until_its_deal_arrives(rig):
    """Shioaji sends no such status, but another broker can, and it may come before the deal."""
    await _long(rig, 1)
    rig.reduce_only()
    assert await rig.send() is True
    await rig.filled("T1")
    assert rig.adapter.live_orders == {}
    assert rig.net() == 1

    assert await rig.send() is False
    await rig.deal("T1")
    assert rig.net() == 0
    assert await rig.send() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnected", [False, True])
async def test_cancelled_close_counts_the_fills_the_broker_reports_until_they_arrive(rig, reconnected):
    """2 lots sent, 1 traded, 1 cancelled; the cancel status comes before the deal."""
    await _long(rig, 2)
    rig.reduce_only()
    assert await rig.send(qty=2) is True
    if reconnected:
        await rig.adapter.invalidate_live_orders(reason="reconnect")
    await rig.cancelled("T1", held=2, cancelled=1)
    assert rig.adapter.live_orders == {}
    assert rig.net() == 2

    assert await rig.send(qty=2) is False
    await rig.deal("T1")
    assert rig.net() == 1
    assert rig.adapter._pending_close_qty(_SYMBOL, Side.SELL) == 0
    assert await rig.send(qty=1) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("known_to", ["both_books", "broker_only"])
@pytest.mark.parametrize("first_ends", ["cancelled", "never_sent"])
async def test_close_is_allowed_again_once_the_first_is_gone(rig, first_ends, known_to):
    """The old reservation was never given back, so a position only the broker knew stayed open."""
    if known_to == "both_books":
        await _long(rig, 1)
    else:
        rig.reference(1)
    rig.reduce_only()
    if first_ends == "never_sent":
        rig.answers = [None]
    assert await rig.send() is True
    if first_ends == "cancelled":
        assert await rig.send() is False
        await rig.cancelled("T1")

    assert await rig.send() is True


@pytest.mark.asyncio
async def test_each_lot_of_a_position_can_be_closed_one_by_one(rig):
    await _long(rig, 3)
    rig.reduce_only()
    for number, broker_after in ((1, 2), (2, 1), (3, 0)):
        assert await rig.send() is True
        await rig.deal(f"T{number}")
        rig.reference(broker_after)

    assert rig.net() == 0
    assert await rig.send() is False


@pytest.mark.asyncio
async def test_short_position_is_covered_once(rig):
    await rig.deal("OPEN", Side.SELL, 1)
    rig.reference(-1)
    rig.reduce_only()

    assert await rig.send(Side.SELL) is False
    assert await rig.send(Side.BUY) is True
    assert await rig.send(Side.BUY) is False
    await rig.deal("T2", Side.BUY)
    assert rig.net() == 0
    assert await rig.send(Side.BUY) is False


@pytest.mark.asyncio
async def test_working_order_on_the_other_side_does_not_hold_back_a_close(rig):
    await _long(rig, 1)
    assert await rig.send(Side.BUY) is True
    rig.reduce_only()

    assert await rig.send(Side.SELL) is True


@pytest.mark.asyncio
async def test_orders_are_unaffected_outside_reduce_only(rig):
    await _long(rig, 1)

    assert [await rig.send() for _ in range(3)] == [True, True, True]


@pytest.mark.parametrize(
    ("broker", "local_before", "local_now", "expected"),
    [
        pytest.param(1, 1, 0, 0, id="long_closed_since"),
        pytest.param(-1, -1, 0, 0, id="short_covered_since"),
        pytest.param(3, 3, 2, 2, id="partly_closed_since"),
        pytest.param(1, 0, -1, 0, id="position_only_the_broker_knew_closed_since"),
        pytest.param(1, 0, 0, 1, id="position_only_the_broker_knows"),
        pytest.param(1, 1, 3, 1, id="fills_never_raise_it"),
        pytest.param(1, 3, 0, 0, id="fills_never_flip_it"),
        pytest.param(0, 0, -1, 0, id="flat_stays_flat"),
    ],
)
def test_reference_shrinks_by_what_filled_since_the_sample(rig, broker, local_before, local_now, expected):
    before = {_SYMBOL: local_before}
    rig.degrade._reference_positions = {_SYMBOL: broker}
    rig.degrade._reference_local_base = before

    assert rig.degrade.reference_net_qty_after_fills(_SYMBOL, local_now) == expected


def test_reference_is_unknown_for_a_symbol_never_sampled(rig):
    assert rig.degrade.reference_net_qty_after_fills("TXFA7", 5) is None


@pytest.mark.asyncio
async def test_fill_that_lands_while_the_broker_is_asked_counts_as_after_the_sample(rig):
    """The broker still says 1, the store already says 0: nothing is left to close."""
    await _long(rig, 1)
    loop = asyncio.get_running_loop()

    def positions() -> list[Any]:
        asyncio.run_coroutine_threadsafe(rig.deal("CLOSE"), loop).result(timeout=5)
        return [SimpleNamespace(code=_SYMBOL, quantity=1, direction="Buy")]

    client = SimpleNamespace(get_positions=positions)
    with patch("hft_platform.execution.reconciliation.MetricsRegistry"):
        service = ReconciliationService(client, rig.store, {}, MagicMock())
        service.platform_degrade_controller = rig.degrade
        await service.sync_portfolio()
    assert rig.degrade.reference_net_qty(_SYMBOL) == 1

    rig.reduce_only()
    assert await rig.send() is False


def test_net_by_symbol_agrees_with_net_for_symbol():
    store = PositionStore()
    store.positions = {
        "a:s1:X": SimpleNamespace(symbol="X", net_qty=2, strategy_id="s1"),
        "a:s2:X": SimpleNamespace(symbol="X", net_qty=-1, strategy_id="s2"),
    }
    store._recovery_positions = {"a:s1:Y": {"symbol": "Y", "net_qty": 3}, "a:Z": {"net_qty": -4}, "bad": None}

    assert store.net_qty_by_symbol() == {"X": 1, "Y": 3, "Z": -4}
    assert all(store.net_qty_for_symbol(s) == q for s, q in store.net_qty_by_symbol().items())


class _Exchange:
    """What is really true: the position, what each order still works, and deals not delivered yet."""

    def __init__(self, rig: Rig, lots: int) -> None:
        self.rig = rig
        self.position = lots
        self.left: dict[str, int] = {}
        self.trades: dict[str, Any] = {}
        self.undelivered: list[str] = []

    def working(self) -> list[str]:
        return [ordno for ordno, left in self.left.items() if left]

    async def send(self, qty: int) -> bool:
        ordno = f"X{len(self.left)}"

        async def accept() -> Any:
            self.left[ordno] = qty
            self.trades[ordno] = _trade(ordno, Side.SELL, qty)
            return self.trades[ordno]

        self.rig.answers = [accept]
        return await self.rig.send(qty=qty)

    def fill(self, ordno: str) -> None:
        self.left[ordno] -= 1
        self.position -= 1
        self.undelivered.append(ordno)

    async def cancel(self, ordno: str) -> None:
        left, self.left[ordno] = self.left[ordno], 0
        await self.rig.cancelled(ordno, held=self.trades[ordno].order.quantity, cancelled=left)

    async def deliver(self, index: int = 0) -> None:
        await self.rig.deal(self.undelivered.pop(index))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(40))
async def test_random_histories_never_cross_flat_and_never_strand_a_position(rig, seed):
    """Fills, late deals, cancels, reconnects and listings in any order.

    At no time may the working closes exceed the real position. Once everything has
    settled, the whole rest of the position must still be closable, once.
    """
    choose = random.Random(seed)
    lots = choose.choice([1, 2, 3])
    await _long(rig, lots)
    market = _Exchange(rig, lots)
    rig.reduce_only()

    for _ in range(40):
        step = choose.choice(["send", "send", "send", "fill", "deliver", "cancel", "reconnect", "sample", "list"])
        working = market.working()
        if step == "send":
            await market.send(choose.choice([1, 1, 2]))
        elif step == "fill" and working:
            market.fill(choose.choice(working))
        elif step == "deliver" and market.undelivered:
            await market.deliver(choose.randrange(len(market.undelivered)))
        elif step == "cancel" and working:
            await market.cancel(choose.choice(working))
        elif step == "reconnect":
            await rig.adapter.invalidate_live_orders(reason="reconnect")
        elif step == "sample" and not market.undelivered:
            rig.reference(market.position)
        elif step == "list":
            await rig.listing([market.trades[ordno] for ordno in working])
        assert sum(market.left.values()) <= market.position

    for ordno in market.working():
        await market.cancel(ordno)
    while market.undelivered:
        await market.deliver()
    rig.reference(market.position)
    assert rig.net() == market.position
    if market.position:
        assert await market.send(market.position) is True
    assert await market.send(1) is False
