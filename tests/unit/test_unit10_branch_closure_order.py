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


def test_lazy_adapter_state_and_closed_pool_sentinels():
    import queue
    from types import SimpleNamespace

    from hft_platform.order import adapter as mod
    from hft_platform.order import broker_worker as bw

    owner = OrderAdapter.__new__(OrderAdapter)
    assert mod._unknown_hold_state(owner) == ({}, set())
    owner._defer_log("info", "queued", {})
    assert owner._deferred_logs.popleft() == ("info", "queued", {})
    with patch.object(mod, "BrokerCallPool") as pool:
        assert owner._get_broker_pool() is owner._get_broker_pool()
        pool.assert_called_once()
    core = SimpleNamespace(queue=queue.Queue())
    core.queue.put(bw._STOP)
    assert bw._PoolCore._reject_unstarted(core, bw.BrokerPoolClosed()) == 0


@pytest.mark.asyncio
async def test_unknown_requery_handles_retirement_and_deferred_settlement(adapter):
    from unittest.mock import AsyncMock

    admission = MagicMock()
    adapter._admission = admission
    admission.cmd_id_for.return_value = None
    adapter._admission_refused_for_key("gone")
    admission.terminal.assert_not_called()
    admission.unknown_held.side_effect = lambda c: c != 1
    admission.order_key_of.side_effect = lambda c: None if c == 2 else "pending"
    adapter._unknown_empty_id_listings = {1: 2}
    adapter._unknown_escalated = {1, 2}
    adapter._restart_recovery = MagicMock(armed=True)
    adapter._settle_escalated_unknowns(admission)
    assert not adapter._unknown_empty_id_listings and not adapter._unknown_escalated
    admission.unknown_terminals.return_value = [(2, "gone"), (3, "unsettled")]
    admission.terminal_when_applied.return_value = False
    adapter._unknown_requery_task = asyncio.get_running_loop().create_future()
    adapter._start_unknown_terminal_requery()
    assert not adapter._unknown_requery_task.done()
    adapter._unknown_requery_task.cancel()
    with patch.object(OrderAdapter, "_list_open_orders_once", AsyncMock(return_value=[])):
        assert await adapter.requery_unknown_terminals() == 0
    admission.terminal_when_applied.assert_called_once_with(3, 0, broker_gone=True)
    adapter._restart_recovery.escalate.return_value = False
    adapter._storm_guard = None
    adapter._escalate_unknown_hold(3, "pending")
    assert adapter._unknown_escalated == {3}


def test_terminal_eviction_preserves_reused_live_trace(adapter, monkeypatch):
    """The clock reads 5 s after boot: an expired entry is one older than the TTL, not one stamped -1."""
    monkeypatch.setattr("hft_platform.order.adapter.time.monotonic", lambda: 5.0)
    adapter._recently_terminal_max = 1
    for key in ("first", "second"):
        adapter.live_orders[key] = object()
        adapter._cmd_trace_id_map[key] = "active"
        adapter._record_recent_terminal(key, "done")
    assert "first" not in adapter._recently_terminal_orders
    adapter._recently_terminal_orders["second"] = (5.0 - adapter._recently_terminal_ttl_s - 1, "done")
    assert not adapter._is_recently_terminal("second")
    assert adapter._cmd_trace_id_map == {"first": "active", "second": "active"}


@pytest.mark.asyncio
async def test_changed_admission_duplicate_and_pool_refusal(adapter):
    from unittest.mock import AsyncMock

    from hft_platform.order import adapter as mod
    from hft_platform.order.broker_worker import BrokerPoolClosed

    cmd = _command(_intent("dup"))
    adapter._admission = MagicMock()
    adapter._admission.matches_unsent.return_value = False
    assert not adapter._send_guard(cmd, object())
    with (
        patch.object(OrderAdapter, "_order_mode_refusal", return_value=None),
        patch.object(OrderAdapter, "_refuse_live_duplicate", return_value=True) as duplicate,
    ):
        assert not await adapter._dispatch_to_api(cmd)
        duplicate.assert_called_once()
    fn = MagicMock()
    assert await adapter._call_api("place_order", fn, intent=cmd.intent) is mod._ADMISSION_REFUSED
    with patch.object(OrderAdapter, "_run_blocking_call", AsyncMock(side_effect=BrokerPoolClosed)):
        assert await adapter._call_api("list_orders", fn) is mod._GUARD_TIMEOUT
    fn.assert_not_called()
