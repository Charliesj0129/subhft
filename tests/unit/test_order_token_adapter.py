"""Order adapter: tokens carry the boot epoch and an unusable epoch refuses new broker orders."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.deadletter import RejectionReason
from hft_platform.order.order_token import (
    REFUSAL_EXHAUSTED,
    REFUSAL_NOT_PERSISTED,
    SAFETY_RESERVE,
    SEQUENCE_BITS,
    SEQUENCE_CAPACITY,
    OrderTokenAllocator,
)
from hft_platform.services import system as system_mod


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
        client.get_exchange = MagicMock(return_value="TSE")
        client.mode = "simulation"
        client.activate_ca = False
        yield OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=128), broker_client=client)


class _StubCodec:
    def encode_side(self, side: Any) -> str:
        return "Buy" if side == Side.BUY else "Sell"

    def encode_tif(self, tif: Any) -> str:
        return "IOC" if tif == TIF.IOC else "ROD"

    def encode_price_type(self, price_type: Any) -> str:
        return str(price_type)


@pytest.fixture
def live(adapter):
    adapter._broker_codec = _StubCodec()
    adapter.price_codec = SimpleNamespace(
        descale=lambda symbol, price: price / 10_000,
        scale=lambda symbol, price: int(round(price * 10_000)),
    )
    adapter._metadata = SimpleNamespace(
        exchange=lambda symbol: "TAIFEX",
        product_type=lambda symbol: "Future",
        order_params=lambda symbol: {},
        price_scale=lambda symbol: 10_000,
    )
    adapter._call_api = AsyncMock(return_value={"seq_no": "S1", "ord_no": "B1"})
    return adapter


def _intent(
    intent_id: int = 1,
    intent_type: IntentType = IntentType.NEW,
    side: Side = Side.BUY,
    price: int = 215_000_000,
    **extra: Any,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id="s1",
        symbol="TMFL6",
        intent_type=intent_type,
        side=side,
        price=price,
        qty=1,
        **extra,
    )


def _cmd(intent: OrderIntent, cmd_id: int = 1) -> OrderCommand:
    return OrderCommand(
        cmd_id=cmd_id,
        intent=intent,
        deadline_ns=2**62,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=0,
    )


def _make_epoch_unpersistable(adapter: OrderAdapter, tmp_path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    adapter._order_token_epoch_path = str(blocker / "order_token_epoch.json")


@pytest.mark.asyncio
async def test_new_order_carries_a_token_built_on_the_persisted_epoch(live):
    assert live.boot_order_token_epoch() is True
    live._token_alloc = OrderTokenAllocator()
    assert live.boot_order_token_epoch() is True

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is True
    token = live._call_api.await_args.kwargs["custom_field"]
    assert token == f"{1 << SEQUENCE_BITS:06X}"
    assert live.order_id_map[token] == "s1:1"


@pytest.mark.asyncio
async def test_new_order_boots_the_epoch_lazily_when_startup_did_not(live, tmp_path):
    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is True
    assert live._call_api.await_args.kwargs["custom_field"] == "000000"
    assert (tmp_path / "order_token_epoch.json").exists()


@pytest.mark.asyncio
async def test_new_order_skips_a_token_the_loaded_order_id_map_already_holds(live):
    live.order_id_map["000000"] = "old:1"
    live.order_id_map["000001"] = "old:2"

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is True
    assert live._call_api.await_args.kwargs["custom_field"] == "000002"
    assert live.order_id_map["000000"] == "old:1"


@pytest.mark.asyncio
async def test_new_order_is_refused_before_the_broker_when_the_epoch_cannot_be_persisted(live, tmp_path):
    _make_epoch_unpersistable(live, tmp_path)

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is False
    live._call_api.assert_not_awaited()
    assert live.live_orders == {}
    assert live._pending_order_keys == set()
    assert live._pending_fill_index == {}
    assert live.order_id_map == {}
    assert live._token_alloc.last_refusal == REFUSAL_NOT_PERSISTED
    live.metrics.order_reject_total.inc.assert_called()


@pytest.mark.asyncio
async def test_new_order_refusal_releases_the_gateway_reservation(live, tmp_path):
    _make_epoch_unpersistable(live, tmp_path)
    live._gateway_dedup = MagicMock()
    live._gateway_exposure = MagicMock()
    cmd = _cmd(_intent(idempotency_key="k1"))

    ok = await live._dispatch_to_api(cmd)

    assert ok is False
    live._gateway_dedup.commit.assert_called_once_with("k1", False, "order_token_unavailable", 0)
    live._gateway_exposure.release_by_command.assert_called_once_with("k1", cmd)


@pytest.mark.asyncio
async def test_order_token_refusal_is_labelled_order_token_unavailable_not_unknown(live, tmp_path):
    _make_epoch_unpersistable(live, tmp_path)
    live._audit_writer = MagicMock()
    labels = live.metrics.order_local_reject_total.labels
    labels.reset_mock()

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is False
    assert RejectionReason.ORDER_TOKEN_UNAVAILABLE.value == "order_token_unavailable"
    labels.assert_any_call(reason="order_token_unavailable")
    assert call(reason="unknown") not in labels.call_args_list
    audit_row = live._audit_writer.log_risk_decision.call_args.args[0]
    assert audit_row["reason_code"] == "ADAPTER_ORDER_TOKEN_UNAVAILABLE"


@pytest.mark.asyncio
async def test_cancel_still_reaches_the_broker_when_the_epoch_cannot_be_persisted(live, tmp_path):
    _make_epoch_unpersistable(live, tmp_path)
    live.live_orders["s1:1"] = {"seq_no": "S1"}
    live._call_api = AsyncMock(return_value={})
    cancel = _intent(intent_id=2, intent_type=IntentType.CANCEL, target_order_id="s1:1")

    await live._dispatch_to_api(_cmd(cancel, cmd_id=2))

    assert live._call_api.await_args.args[0] == "cancel_order"
    assert live._token_alloc.booted is False
    assert live._token_alloc.sequence == 0


@pytest.mark.asyncio
async def test_new_order_is_refused_when_the_epoch_sequence_is_exhausted(live):
    assert live.boot_order_token_epoch() is True
    limit = SEQUENCE_CAPACITY - SAFETY_RESERVE
    live._custom_field_counter = limit

    ok = await live._dispatch_to_api(_cmd(_intent()))

    assert ok is False
    live._call_api.assert_not_awaited()
    assert live.live_orders == {}
    assert live._token_alloc.last_refusal == REFUSAL_EXHAUSTED
    assert live._custom_field_counter == limit


@pytest.mark.asyncio
async def test_force_flat_draws_on_the_safety_reserve_when_new_orders_are_exhausted(live):
    assert live.boot_order_token_epoch() is True
    limit = SEQUENCE_CAPACITY - SAFETY_RESERVE
    live._custom_field_counter = limit
    live.position_store = SimpleNamespace(net_qty_for_symbol=lambda symbol, strategy_id=None: 2, positions={})
    flat = _intent(intent_id=7, intent_type=IntentType.FORCE_FLAT, price=0)

    ok = await live._dispatch_to_api(_cmd(flat, cmd_id=7))

    assert ok is True
    assert live._call_api.await_args.kwargs["custom_field"] == f"{limit:06X}"


@pytest.mark.asyncio
async def test_force_flat_is_refused_when_the_epoch_cannot_be_persisted(live, tmp_path):
    _make_epoch_unpersistable(live, tmp_path)
    live.position_store = SimpleNamespace(net_qty_for_symbol=lambda symbol, strategy_id=None: 2, positions={})
    flat = _intent(intent_id=7, intent_type=IntentType.FORCE_FLAT, price=0)

    ok = await live._dispatch_to_api(_cmd(flat, cmd_id=7))

    assert ok is False
    live._call_api.assert_not_awaited()
    assert live.live_orders == {}
    assert live._pending_fill_index == {}


def test_custom_field_counter_view_follows_the_allocator_sequence(live):
    assert live.boot_order_token_epoch() is True

    first = live._next_custom_field_token()
    second = live._next_custom_field_token()

    assert (first, second) == ("000000", "000001")
    assert live._custom_field_counter == 2


@pytest.mark.asyncio
async def test_system_startup_boots_the_epoch_off_the_event_loop_thread():
    seen: list[bool] = []

    def boot() -> bool:
        try:
            asyncio.get_running_loop()
            seen.append(False)
        except RuntimeError:
            seen.append(True)
        return True

    ready = await system_mod._boot_order_token_epoch(SimpleNamespace(boot_order_token_epoch=boot))

    assert ready is True
    assert seen == [True]


@pytest.mark.asyncio
async def test_system_startup_reports_an_epoch_that_could_not_be_persisted():
    fake_logger = MagicMock()

    with patch.object(system_mod, "logger", fake_logger):
        ready = await system_mod._boot_order_token_epoch(SimpleNamespace(boot_order_token_epoch=lambda: False))

    assert ready is False
    assert fake_logger.critical.call_args.args[0] == "order_token_epoch_unavailable"


@pytest.mark.asyncio
async def test_system_startup_tolerates_an_order_adapter_without_a_token_epoch():
    ready = await system_mod._boot_order_token_epoch(SimpleNamespace())

    assert ready is True
