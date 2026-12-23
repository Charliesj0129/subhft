"""Branch tests for OrderAdapter's platform reduce-only arithmetic (order/adapter.py).

While the platform is in reduce-only mode a NEW may only close existing
exposure. These helpers compute what is closable; an error here either strands
a cover order or lets an opening order through.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.ops.platform_degrade import PlatformDegradeController
from hft_platform.order import adapter as adapter_mod
from hft_platform.order.adapter import OrderAdapter


@pytest.fixture
def adapter(tmp_path, monkeypatch):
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
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as get_dlq,
    ):
        registry.get.return_value = MagicMock()
        latency.get.return_value = MagicMock()
        get_dlq.return_value = AsyncMock()
        client = MagicMock()
        client.place_order = MagicMock(return_value={"seq_no": "A1", "ord_no": "B2"})
        client.cancel_order = MagicMock(return_value={})
        client.update_order = MagicMock(return_value={})
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


def _intent(
    intent_id: int = 1,
    strategy_id: str = "s1",
    symbol: str = "TMFL6",
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    qty: int = 1,
    price: int = 215_000_000,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=price,
        qty=qty,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1, created_ns: int = 0) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=created_ns,
    )


class _Controller:
    def __init__(self, reduce_only_active: bool = True, reference_net: int | None = None) -> None:
        self.reduce_only_active = reduce_only_active
        self.reference_net = reference_net
        self.reserved: list[tuple[str, int]] = []

    def reference_available_net_qty(self, symbol: str) -> int | None:
        return self.reference_net

    def reference_net_after_local_change(self, symbol: str, local_net: int) -> int | None:
        return self.reference_net

    def reserve_reference_close(self, *, symbol: str, qty: int) -> None:
        self.reserved.append((symbol, qty))


def _store(net_by_symbol: dict[str, int]) -> SimpleNamespace:
    return SimpleNamespace(net_qty_for_symbol=lambda symbol: net_by_symbol.get(symbol, 0), positions={})


def test_reduce_only_new_allowed_up_to_local_close_capacity_without_controller(adapter):
    adapter.platform_degrade_controller = None
    adapter.position_store = _store({"TMFL6": 2})

    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.SELL, qty=2)) is True
    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.SELL, qty=3)) is False
    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.BUY, qty=1)) is False


def test_reduce_only_new_capacity_excludes_close_orders_already_working(adapter):
    adapter.platform_degrade_controller = None
    adapter.position_store = _store({"TMFL6": 2})
    adapter.live_orders["s1:1"] = {"contract_code": "TMFL6", "action": "Sell", "qty": 1}

    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.SELL, qty=1)) is True
    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.SELL, qty=2)) is False


def test_reduce_only_new_allowed_by_reference_capacity_when_local_store_is_flat(adapter):
    adapter.platform_degrade_controller = _Controller(reference_net=-4)
    adapter.position_store = _store({})

    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.BUY, qty=4)) is True
    assert adapter._platform_reduce_only_new_order_allowed(_intent(side=Side.BUY, qty=5)) is False


@pytest.mark.parametrize(
    ("net", "side", "qty", "opens_risk"),
    [
        pytest.param(0, Side.BUY, 1, True, id="flat_buy_opens"),
        pytest.param(0, Side.SELL, 1, True, id="flat_sell_opens"),
        pytest.param(3, Side.SELL, 3, False, id="long_sell_all_closes"),
        pytest.param(3, Side.SELL, 4, True, id="long_sell_through_zero_opens"),
        pytest.param(3, Side.BUY, 1, True, id="long_buy_adds"),
        pytest.param(-3, Side.BUY, 3, False, id="short_buy_all_closes"),
        pytest.param(-3, Side.BUY, 4, True, id="short_buy_through_zero_opens"),
        pytest.param(-3, Side.SELL, 1, True, id="short_sell_adds"),
    ],
)
def test_intent_opens_risk_by_net_position_and_side(adapter, net, side, qty, opens_risk):
    adapter.platform_degrade_controller = None
    adapter.position_store = _store({"TMFL6": net})

    assert adapter._intent_opens_risk(_intent(side=side, qty=qty)) is opens_risk


def test_intent_opens_risk_false_for_cancel(adapter):
    adapter.platform_degrade_controller = None
    adapter.position_store = _store({"TMFL6": 0})

    assert adapter._intent_opens_risk(_intent(intent_type=IntentType.CANCEL)) is False


def test_reference_net_position_falls_back_to_local_store_without_controller(adapter):
    adapter.platform_degrade_controller = None
    adapter.position_store = _store({"TMFL6": 5})

    assert adapter._reference_net_position_for_intent(_intent()) == 5


def test_reference_net_position_prefers_controller_value_and_falls_back_on_none(adapter):
    adapter.position_store = _store({"TMFL6": 5})

    adapter.platform_degrade_controller = _Controller(reference_net=-2)
    assert adapter._reference_net_position_for_intent(_intent()) == -2

    adapter.platform_degrade_controller = _Controller(reference_net=None)
    assert adapter._reference_net_position_for_intent(_intent()) == 5


def test_reserve_close_without_controller_changes_nothing(adapter):
    adapter.platform_degrade_controller = None

    assert adapter._reserve_platform_reduce_only_close(_intent(side=Side.SELL, qty=2)) is None
    assert adapter.live_orders == {}


def test_reserve_close_is_skipped_when_reduce_only_is_inactive(adapter):
    controller = _Controller(reduce_only_active=False, reference_net=3)
    adapter.platform_degrade_controller = controller

    adapter._reserve_platform_reduce_only_close(_intent(side=Side.SELL, qty=2))

    assert controller.reserved == []


def test_reserve_close_is_skipped_for_non_new_intents(adapter):
    controller = _Controller(reference_net=3)
    adapter.platform_degrade_controller = controller

    adapter._reserve_platform_reduce_only_close(_intent(intent_type=IntentType.CANCEL, side=Side.SELL, qty=2))

    assert controller.reserved == []


@pytest.mark.parametrize("reference_net", [None, 0, -3], ids=["unknown", "flat", "wrong_direction"])
def test_reserve_close_is_skipped_when_nothing_can_be_closed(adapter, reference_net):
    controller = _Controller(reference_net=reference_net)
    adapter.platform_degrade_controller = controller

    adapter._reserve_platform_reduce_only_close(_intent(side=Side.SELL, qty=2))

    assert controller.reserved == []


def test_reserve_close_books_quantity_when_position_can_be_closed(adapter):
    controller = _Controller(reference_net=3)
    adapter.platform_degrade_controller = controller

    adapter._reserve_platform_reduce_only_close(_intent(side=Side.SELL, qty=2))

    assert controller.reserved == [("TMFL6", 2)]


@pytest.mark.parametrize(
    ("net", "side", "capacity"),
    [
        (3, Side.SELL, 3),
        (-3, Side.BUY, 3),
        (3, Side.BUY, 0),
        (-3, Side.SELL, 0),
        (0, Side.SELL, 0),
        (0, Side.BUY, 0),
    ],
)
def test_close_capacity_counts_only_the_closing_direction(net, side, capacity):
    assert OrderAdapter._close_capacity(net, side) == capacity


def test_pending_close_qty_counts_only_matching_symbol_and_side(adapter):
    adapter.live_orders = {
        "s1:1": {"contract_code": "TMFL6", "action": "Sell", "qty": 2},
        "s1:2": {"contract_code": "TMFL6", "action": "Buy", "qty": 5},
        "s1:3": {"contract_code": "TXFL6", "action": "Sell", "qty": 9},
        "s1:4": adapter_mod._PENDING_SENTINEL,
        "s1:5": adapter_mod._TERMINAL_BEFORE_REGISTERED,
        "s1:6": {"contract_code": "TMFL6", "action": "Sell", "qty": 1},
    }

    assert adapter._pending_close_qty("TMFL6", Side.SELL) == 3
    assert adapter._pending_close_qty("TMFL6", Side.BUY) == 5


def test_platform_net_position_sums_positions_when_store_total_is_not_an_int(adapter):
    adapter.position_store = SimpleNamespace(
        net_qty_for_symbol=lambda symbol: None,
        positions={
            "a": SimpleNamespace(symbol="TMFL6", net_qty=2),
            "b": SimpleNamespace(symbol="TXFL6", net_qty=9),
            "c": SimpleNamespace(symbol="TMFL6", net_qty=-1),
        },
    )

    assert adapter._platform_net_position_for_symbol("TMFL6") == 1
    assert adapter._platform_net_position_for_symbol("TXFL6") == 9
    assert adapter._platform_net_position_for_symbol("2330") == 0


def test_platform_net_position_zero_without_position_store(adapter):
    adapter.position_store = None

    assert adapter._platform_net_position_for_symbol("TMFL6") == 0


def test_platform_reference_price_uses_highest_average_price_of_the_symbol_only(adapter):
    adapter.position_store = SimpleNamespace(
        positions={
            "a": SimpleNamespace(symbol="TMFL6", avg_price_scaled=214_000_000),
            "b": SimpleNamespace(symbol="TXFL6", avg_price_scaled=999_000_000),
            "c": SimpleNamespace(symbol="TMFL6", avg_price_scaled=215_000_000),
            "d": SimpleNamespace(symbol="TMFL6", avg_price_scaled=None),
        }
    )

    assert adapter._platform_reference_price_for_symbol("TMFL6") == 215_000_000
    assert adapter._platform_reference_price_for_symbol("2330") == 0


def test_force_flat_price_zero_request_derives_capped_integer_price_from_reference(adapter):
    adapter._metadata = SimpleNamespace(price_scale=lambda symbol: 10_000)
    adapter.position_store = SimpleNamespace(
        positions={"a": SimpleNamespace(symbol="TMFL6", avg_price_scaled=215_000_000)}
    )

    sell = adapter._force_flat_price("TMFL6", Side.SELL, 0)
    buy = adapter._force_flat_price("TMFL6", Side.BUY, 0)

    assert sell == 199_950_000
    assert buy == 230_050_000
    assert isinstance(sell, int)
    assert isinstance(buy, int)


def test_force_flat_price_without_reference_uses_scale_based_floor_and_ceiling(adapter):
    adapter._metadata = SimpleNamespace(price_scale=lambda symbol: 10_000)
    adapter.position_store = None

    assert adapter._force_flat_price("TMFL6", Side.SELL, 0) == 9_300_000
    assert adapter._force_flat_price("TMFL6", Side.BUY, 0) == 10_700_000


def test_force_flat_price_keeps_explicit_positive_request(adapter):
    assert adapter._force_flat_price("TMFL6", Side.SELL, 123_450_000) == 123_450_000


def _sdk_trade(code: str = "TMFL6", action: str = "Action.Sell", quantity: int = 1) -> SimpleNamespace:
    """The shape of shioaji 1.7.11 ``Trade``: nothing but contract, order and status."""
    return SimpleNamespace(
        contract=SimpleNamespace(code=code),
        order=SimpleNamespace(action=action, quantity=quantity),
        status=None,
    )


def _work(adapter, intent: OrderIntent, trade: Any) -> str:
    key = f"{intent.strategy_id}:{intent.intent_id}"
    adapter.live_orders[key] = trade
    adapter._track_live_order_intent(key, intent, intent.side)
    return key


def _real_controller(*, local: int, broker: int) -> PlatformDegradeController:
    controller = PlatformDegradeController(metrics=MagicMock(), evidence_writer=MagicMock())
    controller.reduce_only_active = True
    controller.update_reference_positions(local_map={"TMFL6": local}, broker_map={"TMFL6": broker})
    return controller


def test_pending_close_qty_reads_an_untracked_sdk_trade(adapter):
    adapter.live_orders = {
        "s1:1": _sdk_trade(quantity=2),
        "s1:2": _sdk_trade(action="Action.Buy", quantity=5),
        "s1:3": _sdk_trade(code="TXFL6", quantity=9),
    }

    assert adapter._pending_close_qty("TMFL6", Side.SELL) == 2
    assert adapter._pending_close_qty("TMFL6", Side.BUY) == 5


def test_pending_close_qty_counts_an_order_still_being_sent(adapter):
    _work(adapter, _intent(side=Side.SELL, qty=2), adapter_mod._PENDING_SENTINEL)

    assert adapter._pending_close_qty("TMFL6", Side.SELL) == 2


def test_pending_close_qty_uses_the_platform_symbol_not_the_broker_code(adapter):
    _work(adapter, _intent(symbol="TMFR1", side=Side.SELL), _sdk_trade(code="TMFL6"))

    assert adapter._pending_close_qty("TMFR1", Side.SELL) == 1


def test_pending_close_qty_counts_only_what_is_left_after_a_partial_fill(adapter):
    key = _work(adapter, _intent(side=Side.SELL, qty=3), _sdk_trade(quantity=3))
    adapter._record_fill_ledger(key, 2)

    assert adapter._pending_close_qty("TMFL6", Side.SELL) == 1


@pytest.mark.parametrize("trade", [_sdk_trade(quantity=2), adapter_mod._PENDING_SENTINEL], ids=["sent", "sending"])
def test_pending_close_qty_counts_a_force_flat_by_the_size_it_closes(adapter, trade):
    # FORCE_FLAT sends abs(net), whatever qty and side its intent carries.
    adapter.position_store = _store({"TMFL6": 2})
    adapter.live_orders["s1:1"] = trade
    adapter._track_live_order_intent("s1:1", _intent(intent_type=IntentType.FORCE_FLAT, side=Side.BUY), Side.SELL)

    assert adapter._pending_close_qty("TMFL6", Side.SELL) == 2


@pytest.mark.parametrize("trade", [_sdk_trade(), adapter_mod._PENDING_SENTINEL], ids=["resting", "sending"])
def test_reduce_only_refuses_a_second_close_when_the_first_predates_the_mode(adapter, trade):
    # The first close was sent before reduce-only, so the controller holds no reservation for it.
    adapter.position_store = _store({"TMFL6": 1})
    adapter.platform_degrade_controller = _real_controller(local=1, broker=1)
    _work(adapter, _intent(intent_id=1, side=Side.SELL), trade)

    assert adapter._platform_degrade_allows(_intent(intent_id=2, side=Side.SELL)) is False


def test_reduce_only_refuses_a_second_close_after_a_reserved_first(adapter):
    adapter.position_store = _store({"TMFL6": 1})
    adapter.platform_degrade_controller = _real_controller(local=1, broker=1)
    first = _intent(intent_id=1, side=Side.SELL)
    assert adapter._platform_degrade_allows(first) is True
    adapter._reserve_platform_reduce_only_close(first)
    _work(adapter, first, _sdk_trade())

    assert adapter._platform_degrade_allows(_intent(intent_id=2, side=Side.SELL)) is False


def test_reduce_only_counts_a_reserved_working_close_once(adapter):
    adapter.position_store = _store({})
    adapter.platform_degrade_controller = _real_controller(local=0, broker=3)
    first = _intent(intent_id=1, side=Side.SELL)
    adapter._reserve_platform_reduce_only_close(first)
    _work(adapter, first, _sdk_trade())

    assert adapter._platform_degrade_allows(_intent(intent_id=2, side=Side.SELL, qty=2)) is True
    assert adapter._platform_degrade_allows(_intent(intent_id=2, side=Side.SELL, qty=3)) is False


def test_reduce_only_refuses_a_close_from_flat_while_the_reference_is_stale(adapter):
    adapter.platform_degrade_controller = _real_controller(local=1, broker=1)
    adapter.position_store = _store({"TMFL6": 0})  # filled since the last reconciliation

    assert adapter._platform_degrade_allows(_intent(side=Side.SELL)) is False


def test_reduce_only_still_closes_a_lot_only_the_broker_knows(adapter):
    adapter.platform_degrade_controller = _real_controller(local=0, broker=1)
    adapter.position_store = _store({})

    assert adapter._platform_degrade_allows(_intent(side=Side.SELL, qty=1)) is True
    assert adapter._platform_degrade_allows(_intent(side=Side.SELL, qty=2)) is False


def test_reduce_only_reference_does_not_grow_when_the_local_book_is_corrected(adapter):
    adapter.platform_degrade_controller = _real_controller(local=0, broker=1)
    adapter.position_store = _store({"TMFL6": 1})  # auto-correct wrote the broker lot

    assert adapter._platform_degrade_allows(_intent(side=Side.SELL, qty=1)) is True
    assert adapter._platform_degrade_allows(_intent(side=Side.SELL, qty=2)) is False


def test_reduce_only_lets_the_close_be_resent_once_the_first_is_cancelled(adapter):
    adapter.position_store = _store({"TMFL6": 1})
    adapter.platform_degrade_controller = _real_controller(local=1, broker=1)
    first = _intent(intent_id=1, side=Side.SELL)
    adapter._reserve_platform_reduce_only_close(first)
    key = _work(adapter, first, _sdk_trade())
    adapter.live_orders.pop(key)
    adapter._untrack_live_order_intent(key)

    assert adapter._platform_degrade_allows(_intent(intent_id=2, side=Side.SELL)) is True


def _ready_to_send(adapter) -> None:
    adapter._validate_client = MagicMock(return_value=True)
    adapter._metadata = SimpleNamespace(
        exchange=lambda symbol: "FUT",
        product_type=lambda symbol: "future",
        order_params=lambda symbol: {},
        price_scale=lambda symbol: 10_000,
    )
    adapter.price_codec.descale.return_value = 21500.0
    adapter._broker_codec = MagicMock()
    adapter._next_custom_field_token = MagicMock(return_value="T1")
    adapter._send_dispatch_rejection = MagicMock()
    adapter._call_api = AsyncMock(return_value=_sdk_trade())


@pytest.mark.asyncio
async def test_two_closes_queued_together_send_only_one(adapter):
    """Both pass the entry gate before either is dispatched; the broker boundary stops the second."""
    _ready_to_send(adapter)
    adapter.position_store = _store({"TMFL6": 1})
    adapter.platform_degrade_controller = _real_controller(local=1, broker=1)
    first, second = _intent(intent_id=1, side=Side.SELL), _intent(intent_id=2, side=Side.SELL)
    for intent in (first, second):
        adapter._platform_degrade_allows(intent)
        adapter._reserve_platform_reduce_only_close(intent)

    await adapter._dispatch_to_api(_cmd(first, cmd_id=1))
    await adapter._dispatch_to_api(_cmd(second, cmd_id=2))

    assert adapter._call_api.await_count == 1
    assert list(adapter.live_orders) == ["s1:1"]
    adapter._send_dispatch_rejection.assert_called_once()
    assert adapter._send_dispatch_rejection.call_args.args[0] is second
    assert adapter._send_dispatch_rejection.call_args.kwargs["phantom_pending"] is False


@pytest.mark.asyncio
async def test_opening_order_queued_before_reduce_only_is_not_sent(adapter):
    _ready_to_send(adapter)
    adapter.position_store = _store({})
    adapter.platform_degrade_controller = _real_controller(local=0, broker=0)

    assert await adapter._dispatch_to_api(_cmd(_intent(side=Side.BUY))) is False

    adapter._call_api.assert_not_awaited()
    assert adapter.live_orders == {}


@pytest.mark.asyncio
async def test_a_reserved_close_of_a_broker_only_lot_is_not_blocked_by_its_own_reservation(adapter):
    _ready_to_send(adapter)
    adapter.position_store = _store({})
    adapter.platform_degrade_controller = _real_controller(local=0, broker=1)
    close = _intent(side=Side.SELL)
    assert adapter._platform_degrade_allows(close) is True
    adapter._reserve_platform_reduce_only_close(close)

    await adapter._dispatch_to_api(_cmd(close))

    assert adapter._call_api.await_count == 1
