"""A fresh NEW refused by a full dedup window must release its pending slot once.

The window holds no record for a refused key, so nothing was reserved or sent:
the strategy incremented its pending counter at submit and only a rejection
feedback decrements it. Without one, R47 keeps ``_pending_buy`` counted and,
with position -1 and max_pos 1, two refused covers leave
``pos + pending_buy == max_pos``, so no cover is ever quoted again once
capacity returns.

A duplicate of a live order is refused by the same window but must NOT release:
that slot belongs to the live order and returns with its fill or cancel.
Fresh and duplicate are told apart by the order tracking (exposure store in the
gateway, live orders in the adapter), never by the refusal text.
"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    RiskDecision,
    RiskFeedback,
    Side,
    StormGuardState,
)
from hft_platform.core import timebase
from hft_platform.events import LOBStatsEvent
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope, TypedIntentView
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.strategies.r47_maker import R47MakerStrategy

_SYMBOL = "TMFD6"
_STRATEGY = "r47_maker"


def _intent(
    key: str,
    intent_id: int = 1,
    side: Side = Side.BUY,
    intent_type: IntentType = IntentType.NEW,
    price: int = 1_000_000,
    strategy_id: str = _STRATEGY,
    symbol: str = _SYMBOL,
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=price,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
    )


def _typed_frame(intent: OrderIntent) -> tuple:
    return (
        "typed_intent_v1",
        intent.intent_id,
        intent.strategy_id,
        intent.symbol,
        int(intent.intent_type),
        int(intent.side),
        intent.price,
        intent.qty,
        int(intent.tif),
        "",
        0,
        0,
        "",
        "",
        intent.idempotency_key,
        0,
        0,
        "LMT",
    )


def _full_window() -> IdempotencyStore:
    store = IdempotencyStore(window_size=1, persist_enabled=False)
    assert store.check_or_reserve_protected("held") is None
    return store


def _restore_capacity(store: IdempotencyStore) -> None:
    store.commit("held", True, "OK", 1)


def _drain(sink: asyncio.Queue) -> list[RiskFeedback]:
    out: list[RiskFeedback] = []
    while not sink.empty():
        out.append(sink.get_nowait())
    return out


def _gateway(
    dedup: IdempotencyStore,
    sink: asyncio.Queue,
    exposure: ExposureStore | None = None,
    evaluate=None,
) -> GatewayService:
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    risk_engine = SimpleNamespace(
        typed_frame_view=lambda frame: TypedIntentView(*frame[1:]),
        evaluate=evaluate or (lambda intent: RiskDecision(approved=False, intent=intent, reason_code="TEST_REJECT")),
    )
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=risk_engine,
        order_adapter=SimpleNamespace(),
        exposure_store=exposure if exposure is not None else ExposureStore(),
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=sink,
    )
    service._metrics_enabled = False
    service._emit_reject = MagicMock()
    return service


def _envelope(intent: OrderIntent, typed: bool):
    if typed:
        return TypedIntentEnvelope(payload=_typed_frame(intent), enqueued_ns=0, ack_token=intent.idempotency_key)
    return IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=intent.idempotency_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_gateway_fresh_new_refused_by_full_window_releases_pending_once(typed):
    dedup = _full_window()
    sink: asyncio.Queue = asyncio.Queue()
    service = _gateway(dedup, sink)

    await service._process_envelope(_envelope(_intent("fresh", intent_id=7), typed))

    service._emit_reject.assert_called_once_with("DEDUP_CAPACITY")
    feedbacks = _drain(sink)
    assert len(feedbacks) == 1
    assert feedbacks[0].intent_id == 7
    assert feedbacks[0].strategy_id == _STRATEGY
    assert feedbacks[0].symbol == _SYMBOL
    assert feedbacks[0].side == Side.BUY
    assert feedbacks[0].reason_code == "DEDUP_CAPACITY"
    assert feedbacks[0].was_approved is False
    assert dedup.size() == 1
    assert dedup.check_or_reserve_protected("held").approved is None


@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [False, True])
async def test_gateway_duplicate_of_live_order_refused_by_full_window_does_not_release_pending(typed):
    exposure = ExposureStore()
    live = _intent("live", intent_id=1)
    assert exposure.check_and_update(ExposureKey("default", _STRATEGY, _SYMBOL), live, order_key="live") == (
        True,
        "OK",
    )
    exposure.bind_order_command("live", SimpleNamespace(intent=live))
    assert exposure.has_order("live") and exposure.has_order_command("live")
    dedup = _full_window()
    sink: asyncio.Queue = asyncio.Queue()
    service = _gateway(dedup, sink, exposure=exposure)

    await service._process_envelope(_envelope(_intent("live", intent_id=2), typed))

    service._emit_reject.assert_called_once_with("DEDUP_CAPACITY")
    assert _drain(sink) == []
    assert exposure.has_order("live")
    assert exposure.global_notional == 1_000_000


@pytest.mark.asyncio
async def test_gateway_amend_refused_by_full_window_does_not_release_pending():
    dedup = _full_window()
    sink: asyncio.Queue = asyncio.Queue()
    service = _gateway(dedup, sink)

    await service._process_envelope(_envelope(_intent("amend", intent_type=IntentType.AMEND), typed=False))

    service._emit_reject.assert_called_once_with("DEDUP_CAPACITY")
    assert _drain(sink) == []


@pytest.fixture
def tmp_config(tmp_path):
    cfg = tmp_path / "order_config.yaml"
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


@pytest.fixture
def adapter(tmp_config):
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as metrics_registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency_recorder,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq"),
        patch.dict(os.environ, {"HFT_GATEWAY_ENABLED": "0"}, clear=False),
    ):
        metrics_registry.get.return_value = MagicMock()
        latency_recorder.get.return_value = MagicMock()
        client = MagicMock()
        client.get_exchange = MagicMock(return_value="TAIFEX")
        built = OrderAdapter(config_path=tmp_config, order_queue=asyncio.Queue(), broker_client=client)
        built._dedup_store = _full_window()
        built.set_rejection_sink(asyncio.Queue())
        yield built


def _command(intent: OrderIntent) -> OrderCommand:
    now = timebase.now_ns()
    return OrderCommand(
        cmd_id=intent.intent_id,
        intent=intent,
        deadline_ns=now + 10_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=now,
    )


def _register_live(adapter: OrderAdapter, intent: OrderIntent) -> None:
    order_key = f"{intent.strategy_id}:{intent.intent_id}"
    adapter.live_orders[order_key] = {"id": f"broker-{intent.intent_id}"}
    adapter._track_live_order_intent(order_key, intent, intent.side)


@pytest.mark.asyncio
async def test_adapter_fresh_new_refused_by_full_window_releases_pending_once(adapter):
    assert await adapter.execute(_command(_intent("fresh", intent_id=7))) is False

    feedbacks = _drain(adapter._rejection_sink)
    assert len(feedbacks) == 1
    assert feedbacks[0].intent_id == 7
    assert feedbacks[0].strategy_id == _STRATEGY
    assert feedbacks[0].symbol == _SYMBOL
    assert feedbacks[0].side == Side.BUY
    assert feedbacks[0].reason_code == "dedup_capacity"
    assert feedbacks[0].was_approved is False
    assert adapter._dedup_store.size() == 1
    assert adapter._dedup_store.check_or_reserve_protected("held").approved is None


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["same_key_other_intent_id", "same_intent_id_other_key"])
async def test_adapter_duplicate_of_live_order_refused_by_full_window_does_not_release_pending(adapter, evidence):
    _register_live(adapter, _intent("live", intent_id=1))
    if evidence == "same_key_other_intent_id":
        repeat = _intent("live", intent_id=2)
    else:
        repeat = _intent("replayed", intent_id=1)

    assert await adapter.execute(_command(repeat)) is False

    assert _drain(adapter._rejection_sink) == []
    assert adapter._dedup_store.size() == 1


@pytest.mark.asyncio
async def test_adapter_amend_refused_by_full_window_does_not_release_pending(adapter):
    assert await adapter.execute(_command(_intent("amend", intent_type=IntentType.AMEND))) is False

    assert _drain(adapter._rejection_sink) == []


@pytest.mark.asyncio
async def test_adapter_live_order_scan_ignores_other_keys(adapter):
    _register_live(adapter, _intent("live", intent_id=1))

    assert adapter._idempotency_key_is_live(_intent("live", intent_id=2)) is True
    assert adapter._idempotency_key_is_live(_intent("other", intent_id=2)) is False


class _Ctx:
    def __init__(self) -> None:
        self.positions: dict[str, int] = {}
        self.strategy_id = _STRATEGY
        self._seq = 0

    def place_order(self, *, symbol, side, price, qty, tif=TIF.LIMIT, intent_type=IntentType.NEW, **_kw):
        self._seq += 1
        return _intent(
            f"cover-{self._seq}",
            intent_id=self._seq,
            side=side,
            intent_type=intent_type,
            price=price,
            symbol=symbol,
        )


def _short_one_strategy() -> R47MakerStrategy:
    strategy = R47MakerStrategy(
        strategy_id=_STRATEGY,
        pe_danger_threshold=0.55,
        pe_window=100,
        queue_cancel_threshold=0.7,
        mfg_skew_z_threshold=2.0,
        spread_threshold_pts=5,
        toxicity_max=700,
        qi_skew_threshold=0.1,
        qi_widen_ticks=1,
        max_pos=1,
        quote_cooldown_ms=0,
    )
    strategy.symbols = {_SYMBOL}
    strategy.ctx = _Ctx()
    strategy._generated_intents = []
    strategy.seed_local_pos({_SYMBOL: -1})
    return strategy


def _stats(mid_pts: int) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=_SYMBOL,
        ts=0,
        imbalance=0.0,
        best_bid=(mid_pts - 3) * 10_000,
        best_ask=(mid_pts + 3) * 10_000,
        bid_depth=100,
        ask_depth=100,
        mid_price_x2=mid_pts * 2 * 10_000,
        spread_scaled=6 * 10_000,
    )


def _take_covers(strategy: R47MakerStrategy, mid_pts: int) -> list[OrderIntent]:
    strategy._generated_intents.clear()
    strategy.on_stats(_stats(mid_pts))
    return [i for i in strategy._generated_intents if i.intent_type == IntentType.NEW]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["gateway", "adapter"])
async def test_r47_quotes_cover_again_after_full_window_refusals_once_capacity_returns(path, request):
    strategy = _short_one_strategy()
    if path == "gateway":
        dedup = _full_window()
        sink: asyncio.Queue = asyncio.Queue()
        service = _gateway(dedup, sink)

        async def submit(intent: OrderIntent) -> None:
            await service._process_envelope(_envelope(intent, typed=False))
    else:
        built = request.getfixturevalue("adapter")
        dedup = built._dedup_store
        sink = built._rejection_sink

        async def submit(intent: OrderIntent) -> None:
            await built.execute(_command(intent))

    def deliver_feedback() -> list[RiskFeedback]:
        feedbacks = _drain(sink)
        for feedback in feedbacks:
            strategy.on_risk_feedback(feedback)
        return feedbacks

    first = _take_covers(strategy, 1000)
    assert [i.side for i in first] == [Side.BUY]
    assert strategy._pending_buy[_SYMBOL] == 1
    await submit(first[0])
    assert len(deliver_feedback()) == 1
    assert strategy._pending_buy[_SYMBOL] == 0

    repriced = _take_covers(strategy, 1010)
    assert [i.side for i in repriced] == [Side.BUY]
    assert repriced[0].price != first[0].price
    assert strategy._pending_buy[_SYMBOL] == 1
    await submit(repriced[0])
    assert len(deliver_feedback()) == 1
    assert strategy._pending_buy[_SYMBOL] == 0

    _restore_capacity(dedup)

    resumed = _take_covers(strategy, 1020)
    assert [i.side for i in resumed] == [Side.BUY]
    await submit(resumed[0])
    assert dedup._records.get(resumed[0].idempotency_key) is not None
    assert "held" not in dedup._records
    refused = [f for f in deliver_feedback() if f.reason_code in {"DEDUP_CAPACITY", "dedup_capacity"}]
    assert refused == []


@pytest.mark.asyncio
async def test_r47_without_feedback_freezes_cover_after_two_refusals():
    strategy = _short_one_strategy()
    first = _take_covers(strategy, 1000)
    repriced = _take_covers(strategy, 1010)
    assert len(first) == 1 and len(repriced) == 1
    assert strategy._pending_buy[_SYMBOL] == 2

    assert _take_covers(strategy, 1020) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["gateway", "adapter"])
async def test_pending_slot_remains_owned_by_live_order_after_capacity_refusal_replay(path, adapter):
    strategy = _short_one_strategy()
    strategy._pending_buy[_SYMBOL] = 2
    live = _intent("live", intent_id=1)
    refused = _intent("fresh", intent_id=2)
    _register_live(adapter, live)
    if path == "gateway":
        exposure = ExposureStore()
        assert exposure.check_and_update(ExposureKey("default", _STRATEGY, _SYMBOL), live, order_key="live")[0]
        exposure.bind_order_command("live", _command(live))
        service = _gateway(_full_window(), adapter._rejection_sink, exposure)

        async def submit():
            await service._process_envelope(_envelope(refused, typed=False))
    else:

        async def submit():
            assert await adapter.execute(_command(refused)) is False

    for _ in range(2):
        await submit()
        for feedback in _drain(adapter._rejection_sink):
            strategy.on_risk_feedback(feedback)
    assert strategy._pending_buy[_SYMBOL] == 1
    assert list(adapter.live_orders) == [f"{_STRATEGY}:1"]


@pytest.mark.asyncio
async def test_legacy_halt_preserves_pending_for_duplicate_live_order(adapter):
    live = _intent("live")
    _register_live(adapter, live)
    adapter._dedup_store = IdempotencyStore(persist_enabled=False)
    adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT, is_halt_exempt=lambda _: False)
    for _ in range(2):
        assert await adapter.execute(_command(live)) is False
    assert adapter._rejection_sink.empty()
    assert f"{_STRATEGY}:1" in adapter.live_orders


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["backpressure", "halt", "deadline"])
async def test_worker_local_refusal_completes_gateway_reservation_before_next_new(adapter, reason):
    from unittest.mock import AsyncMock

    adapter._dedup_store = None
    adapter._api_coalesce_window_s = 0
    adapter.running = True
    intent = _intent("first")
    cmd = _command(intent)
    if reason == "deadline":
        cmd.deadline_ns = 1
    dedup = IdempotencyStore(window_size=1, persist_enabled=False)
    exposure = ExposureStore()
    assert dedup.check_or_reserve_protected("first") is None
    assert exposure.check_and_update(ExposureKey("default", _STRATEGY, _SYMBOL), intent, order_key="first")[0]
    exposure.bind_order_command("first", cmd)
    adapter._gateway_dedup = dedup
    adapter._gateway_exposure = exposure
    adapter._storm_guard = SimpleNamespace(
        state=StormGuardState.HALT if reason == "halt" else StormGuardState.NORMAL,
        is_halt_exempt=lambda _: False,
    )
    adapter._backpressure_blocks = lambda _: reason == "backpressure"
    adapter._dispatch_to_api = AsyncMock()
    adapter._dlq.add = AsyncMock()
    original_feedback = adapter._send_dispatch_rejection

    def feedback(*args, **kwargs):
        result = original_feedback(*args, **kwargs)
        adapter.running = False
        return result

    adapter._send_dispatch_rejection = feedback
    adapter._api_queue.put_nowait(cmd)
    await asyncio.wait_for(adapter._api_worker(), timeout=1)
    record = dedup.check_or_reserve_protected("first")
    assert record.approved is False
    assert not exposure.has_order("first")
    assert exposure.global_notional == 0
    assert len(_drain(adapter._rejection_sink)) == 1
    assert dedup.check_or_reserve_protected("next") is None
    adapter._dispatch_to_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_order_refused_at_live_tracking_capacity_preserves_cancel_handle(adapter):
    live = _intent("live")
    _register_live(adapter, live)
    adapter._live_orders_max_size = 1
    adapter._dedup_store = IdempotencyStore(persist_enabled=False)
    adapter._dispatch_to_api = MagicMock()
    assert await adapter.execute(_command(_intent("fresh", intent_id=2))) is False
    feedbacks = _drain(adapter._rejection_sink)
    assert len(feedbacks) == 1
    assert feedbacks[0].intent_id == 2
    assert adapter._live_order_intents[f"{_STRATEGY}:1"][0] is live
    assert list(adapter.live_orders) == [f"{_STRATEGY}:1"]
    adapter._dispatch_to_api.assert_not_called()
