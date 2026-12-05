"""Refusals never release a slot that belongs to a live order, and never drop its cancel handle.

Covers the review of PR 764: a full dedup window refusing the same intent twice,
a gate that runs before the idempotency check refusing a repeat of a live order,
and a full live-order table, which refuses a NEW instead of evicting a live order.
"""

from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    RiskFeedback,
    Side,
    StormGuardState,
)
from hft_platform.core import timebase
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore, RefusalReleaseLedger
from hft_platform.gateway.exposure import ExposureKey, ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService
from hft_platform.order.adapter import OrderAdapter
from hft_platform.order.dispatch_outcome import DispatchOutcome

_SYMBOL = "TMFD6"
_STRATEGY = "r47_maker"


def _intent(
    key: str,
    intent_id: int = 1,
    intent_type: IntentType = IntentType.NEW,
    target_order_id: str = "",
) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=_STRATEGY,
        symbol=_SYMBOL,
        intent_type=intent_type,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
        target_order_id=target_order_id,
    )


def _command(intent: OrderIntent) -> OrderCommand:
    now = timebase.now_ns()
    return OrderCommand(
        cmd_id=intent.intent_id,
        intent=intent,
        deadline_ns=now + 10_000_000_000,
        storm_guard_state=StormGuardState.NORMAL,
        created_ns=now,
    )


def _drain(sink: asyncio.Queue) -> list[RiskFeedback]:
    out: list[RiskFeedback] = []
    while not sink.empty():
        out.append(sink.get_nowait())
    return out


def _full_window() -> IdempotencyStore:
    store = IdempotencyStore(window_size=1, persist_enabled=False)
    assert store.check_or_reserve_protected("held") is None
    return store


@pytest.fixture
def adapter(tmp_path):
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
        built = OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(), broker_client=client)
        built._dedup_store = IdempotencyStore(persist_enabled=False)
        built.set_rejection_sink(asyncio.Queue())
        yield built


def _register_live(adapter: OrderAdapter, intent: OrderIntent) -> str:
    order_key = f"{intent.strategy_id}:{intent.intent_id}"
    adapter.live_orders[order_key] = {"id": f"broker-{intent.intent_id}"}
    adapter._live_orders_inserted_at[order_key] = time.monotonic()
    adapter._track_live_order_intent(order_key, intent, intent.side)
    return order_key


def _halt(adapter: OrderAdapter) -> None:
    adapter._storm_guard = SimpleNamespace(state=StormGuardState.HALT, is_halt_exempt=lambda _: False)


def test_ledger_claims_an_intent_once_and_each_identity_separately():
    ledger = RefusalReleaseLedger()

    assert ledger.claim(_STRATEGY, 1, "k") is True
    assert ledger.claim(_STRATEGY, 1, "k") is False
    assert ledger.claim(_STRATEGY, 2, "k") is True
    assert ledger.claim(_STRATEGY, 1, "other") is True
    assert ledger.claim("other_strategy", 1, "k") is True
    assert len(ledger) == 4


def test_ledger_never_claims_a_forgotten_intent_again():
    ledger = RefusalReleaseLedger(max_entries=3)
    first_pass = [ledger.claim(_STRATEGY, intent_id, f"k-{intent_id}") for intent_id in range(1, 101)]
    assert all(first_pass)
    assert len(ledger) == 3

    replays = [ledger.claim(_STRATEGY, intent_id, f"k-{intent_id}") for intent_id in range(1, 101)]

    assert not any(replays)


def test_ledger_still_claims_a_new_intent_after_forgetting_older_ones():
    ledger = RefusalReleaseLedger(max_entries=2)
    assert [ledger.claim(_STRATEGY, intent_id, "k") for intent_id in (1, 2, 3)] == [True, True, True]

    assert ledger.claim(_STRATEGY, 1, "k") is False
    assert ledger.claim(_STRATEGY, 4, "k") is True
    assert ledger.claim("other_strategy", 1, "k") is True


def test_ledger_denies_an_out_of_order_first_refusal_below_the_horizon():
    ledger = RefusalReleaseLedger(max_entries=1)
    assert ledger.claim(_STRATEGY, 10, "a") is True
    assert ledger.claim(_STRATEGY, 11, "b") is True

    assert ledger.claim(_STRATEGY, 5, "never-seen") is False


def test_ledger_bounds_the_number_of_strategy_horizons():
    ledger = RefusalReleaseLedger(max_entries=1, max_strategies=2)
    for index in range(5):
        assert ledger.claim(f"strategy-{index}", 1, "a") is True
        assert ledger.claim(f"strategy-{index}", 2, "b") is True

    assert len(ledger._horizon) == 2
    assert len(ledger) == 1


def test_ledger_defaults_to_the_configured_dedup_window(monkeypatch):
    monkeypatch.setenv("HFT_DEDUP_WINDOW_SIZE", "37")

    assert RefusalReleaseLedger()._max_entries == 37
    assert IdempotencyStore(persist_enabled=False).window_size == 37


def test_gateway_ledger_is_sized_to_the_dedup_window():
    policy = GatewayPolicy()
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=SimpleNamespace(evaluate=lambda intent: None),
        order_adapter=SimpleNamespace(),
        exposure_store=ExposureStore(),
        dedup_store=IdempotencyStore(window_size=123, persist_enabled=False),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
    )

    assert service._capacity_refusal_ledger._max_entries == 123


@pytest.mark.asyncio
async def test_adapter_replay_after_the_ledger_forgot_the_intent_releases_nothing(adapter):
    adapter._dedup_store = _full_window()
    adapter._capacity_refusal_ledger = RefusalReleaseLedger(max_entries=2)

    for intent_id in range(1, 6):
        assert await adapter.execute(_command(_intent(f"fresh-{intent_id}", intent_id=intent_id))) is False
    assert sorted(f.intent_id for f in _drain(adapter._rejection_sink)) == [1, 2, 3, 4, 5]

    assert await adapter.execute(_command(_intent("fresh-1", intent_id=1))) is False

    assert _drain(adapter._rejection_sink) == []


@pytest.mark.asyncio
async def test_adapter_releases_each_distinct_intent_refused_by_full_window_once(adapter):
    adapter._dedup_store = _full_window()

    for _ in range(2):
        for intent_id in (5, 6):
            assert await adapter.execute(_command(_intent(f"fresh-{intent_id}", intent_id=intent_id))) is False

    feedbacks = _drain(adapter._rejection_sink)
    assert sorted(f.intent_id for f in feedbacks) == [5, 6]
    assert all(f.was_approved is False for f in feedbacks)


@pytest.mark.asyncio
async def test_gateway_releases_each_distinct_intent_refused_by_full_window_once():
    sink: asyncio.Queue = asyncio.Queue()
    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=2),
        risk_engine=SimpleNamespace(evaluate=lambda intent: None),
        order_adapter=SimpleNamespace(),
        exposure_store=ExposureStore(),
        dedup_store=_full_window(),
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=sink,
    )
    service._metrics_enabled = False

    for _ in range(2):
        for intent_id in (5, 6):
            intent = _intent(f"fresh-{intent_id}", intent_id=intent_id)
            await service._process_envelope(
                IntentEnvelope(intent=intent, enqueued_ns=0, ack_token=intent.idempotency_key)
            )

    feedbacks = _drain(sink)
    assert sorted(f.intent_id for f in feedbacks) == [5, 6]
    assert {f.reason_code for f in feedbacks} == {"DEDUP_CAPACITY"}


def test_empty_key_is_not_matched_against_live_orders_without_a_key(adapter):
    _register_live(adapter, _intent("", intent_id=1))

    assert adapter._idempotency_key_is_live(_intent("", intent_id=2)) is False
    assert adapter._idempotency_key_is_live(_intent("", intent_id=1)) is True


@pytest.mark.asyncio
async def test_halt_still_releases_the_slot_of_a_fresh_new(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    _halt(adapter)

    assert await adapter.execute(_command(_intent("fresh", intent_id=2))) is False

    feedbacks = _drain(adapter._rejection_sink)
    assert [(f.intent_id, f.reason_code, f.was_approved) for f in feedbacks] == [(2, "dispatch_halt_reject", False)]


@pytest.mark.asyncio
async def test_halt_repeat_of_live_order_by_key_releases_nothing_and_keeps_dedup_record(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    assert adapter._dedup_store.check_or_reserve_protected("live") is None
    _halt(adapter)

    assert await adapter.execute(_command(_intent("live", intent_id=2))) is False

    assert _drain(adapter._rejection_sink) == []
    assert adapter._dedup_store.check_or_reserve_protected("live").approved is None


@pytest.mark.asyncio
async def test_order_mode_repeat_of_live_order_releases_nothing(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    adapter._order_mode_refusal = lambda _intent: "order_mode_disabled"

    assert await adapter.execute(_command(_intent("live", intent_id=1))) is False
    assert _drain(adapter._rejection_sink) == []

    assert await adapter.execute_with_outcome(_command(_intent("fresh", intent_id=2))) is DispatchOutcome.NOT_SENT
    feedbacks = _drain(adapter._rejection_sink)
    assert [(f.intent_id, f.reason_code) for f in feedbacks] == [(2, "order_mode_disabled")]


@pytest.mark.asyncio
async def test_live_capacity_refuses_fresh_new_with_one_feedback_and_resolves_its_dedup_key(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    adapter._live_orders_max_size = 1
    adapter._dispatch_to_api = AsyncMock(return_value=True)

    outcome = await adapter.execute_with_outcome(_command(_intent("fresh", intent_id=2)))

    assert outcome is DispatchOutcome.NOT_SENT
    feedbacks = _drain(adapter._rejection_sink)
    assert [(f.intent_id, f.reason_code, f.was_approved) for f in feedbacks] == [(2, "live_order_capacity", False)]
    assert adapter._dedup_store.check_or_reserve_protected("fresh").approved is False
    adapter._dispatch_to_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_capacity_repeat_of_live_order_releases_nothing(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    adapter._live_orders_max_size = 1
    adapter._dispatch_to_api = AsyncMock(return_value=True)

    outcome = await adapter.execute_with_outcome(_command(_intent("live", intent_id=2)))

    assert outcome is False
    assert _drain(adapter._rejection_sink) == []
    assert list(adapter.live_orders) == [f"{_STRATEGY}:1"]
    assert adapter._dedup_store.check_or_reserve_protected("live").approved is False
    adapter._dispatch_to_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_capacity_does_not_refuse_a_cancel(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    adapter._live_orders_max_size = 1
    adapter._dispatch_to_api = AsyncMock(return_value=True)
    cancel = _intent("cancel-1", intent_id=3, intent_type=IntentType.CANCEL, target_order_id=f"{_STRATEGY}:1")

    assert await adapter.execute(_command(cancel)) is True

    adapter._dispatch_to_api.assert_awaited_once()
    assert _drain(adapter._rejection_sink) == []


@pytest.mark.asyncio
async def test_live_capacity_admits_a_new_below_the_cap(adapter):
    _register_live(adapter, _intent("live", intent_id=1))
    adapter._live_orders_max_size = 2
    adapter._dispatch_to_api = AsyncMock(return_value=True)

    assert await adapter.execute(_command(_intent("fresh", intent_id=2))) is True

    adapter._dispatch_to_api.assert_awaited_once()
    assert _drain(adapter._rejection_sink) == []


@pytest.mark.asyncio
async def test_sweep_over_capacity_keeps_every_live_order_and_its_cancel_handle(adapter):
    keys = [_register_live(adapter, _intent(f"live-{i}", intent_id=i)) for i in (1, 2, 3)]
    adapter._live_orders_max_size = 1
    adapter._live_orders_ttl_s = 10_000.0
    adapter.check_unconfirmed_cancels = AsyncMock(return_value=0)

    evicted = await adapter.sweep_stale_live_orders()

    assert evicted == 0
    assert sorted(adapter.live_orders) == keys
    assert sorted(adapter._live_order_intents) == keys
    assert sorted(adapter._live_orders_inserted_at) == keys
    assert _drain(adapter._rejection_sink) == []


def _gateway_queued_new(adapter: OrderAdapter, reason: str):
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
    return cmd, dedup, exposure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "recorded_reason"),
    [
        ("halt", "STORMGUARD_HALT_SKIP"),
        ("deadline", "DEADLINE_EXPIRED"),
        ("backpressure", "dispatch_broker_backpressure"),
    ],
)
async def test_worker_local_refusal_commits_the_gateway_record_once_without_a_blocked_overwrite(
    adapter, reason, recorded_reason
):
    _cmd, dedup, exposure = _gateway_queued_new(adapter, reason)

    with patch("hft_platform.gateway.dedup.logger") as dedup_logger:
        await asyncio.wait_for(adapter._api_worker(), timeout=1)

    dedup_logger.warning.assert_not_called()
    record = dedup.check_or_reserve_protected("first")
    assert (record.approved, record.reason_code) == (False, recorded_reason)
    assert not exposure.has_order("first")
    assert exposure.global_notional == 0
    assert len(_drain(adapter._rejection_sink)) == 1
