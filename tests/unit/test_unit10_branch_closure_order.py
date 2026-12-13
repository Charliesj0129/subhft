"""Unit 10 money-safety branches in order/adapter.py and gateway/dedup.py.

A refused NEW releases its pending slot once, however the refusal ledger was
built, and the dedup horizon of a strategy only ever moves forward.
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import MagicMock, patch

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
from hft_platform.gateway.dedup import IdempotencyStore, RefusalReleaseLedger
from hft_platform.order.adapter import OrderAdapter, _PhantomEntry

STRATEGY = "r47_maker"
SYMBOL = "TMFD6"
PRICE_SCALED = 1_000_000


def _intent(key: str, intent_id: int = 1, intent_type: IntentType = IntentType.NEW) -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=STRATEGY,
        symbol=SYMBOL,
        intent_type=intent_type,
        side=Side.BUY,
        price=PRICE_SCALED,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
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


def test_ledger_horizon_does_not_move_back_when_a_lower_id_is_forgotten_after_a_higher_one():
    ledger = RefusalReleaseLedger(max_entries=2)
    assert ledger.claim(STRATEGY, 5, "a") is True
    assert ledger.claim(STRATEGY, 3, "b") is True
    assert ledger.claim(STRATEGY, 7, "c") is True
    assert ledger.claim(STRATEGY, 8, "d") is True

    assert ledger.claim(STRATEGY, 4, "never-seen") is False
    assert ledger.claim(STRATEGY, 5, "other-key") is False
    assert ledger.claim(STRATEGY, 6, "fresh") is True


@pytest.mark.asyncio
async def test_adapter_without_a_capacity_ledger_builds_one_and_releases_a_refused_new_once(adapter):
    adapter._dedup_store = _full_window()
    adapter._capacity_refusal_ledger = None

    for _ in range(2):
        assert await adapter.execute(_command(_intent("fresh-5", intent_id=5))) is False

    feedbacks = _drain(adapter._rejection_sink)
    assert [(f.intent_id, f.reason_code, f.was_approved) for f in feedbacks] == [(5, "dedup_capacity", False)]
    assert isinstance(adapter._capacity_refusal_ledger, RefusalReleaseLedger)


def test_adapter_capacity_release_is_never_claimed_for_a_non_new_intent(adapter):
    adapter._capacity_refusal_ledger = None
    cancel = _intent("k", intent_id=3, intent_type=IntentType.CANCEL)

    assert adapter._claim_capacity_release(cancel) is False
    assert adapter._capacity_refusal_ledger is None


def test_phantom_entry_claim_cannot_change_between_the_two_reads_of_a_release():
    """``_release_phantoms`` reads ``record.claim`` under the lock and again after it.

    The guard that skips a record whose claim vanished in between needs a mutable
    record. ``_PhantomEntry`` is a NamedTuple, so the second read always equals
    the first. A mutable record makes this test fail and that guard needs a test.
    """
    record = _PhantomEntry(
        monotonic_ts=1.0,
        symbol=SYMBOL,
        created_ns=1,
        intent=_intent("k"),
        side=int(Side.BUY),
    )

    assert isinstance(record, tuple)
    with pytest.raises(AttributeError):
        record.claim = object()
    assert record.claim is None
