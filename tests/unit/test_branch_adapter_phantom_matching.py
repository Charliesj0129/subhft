"""Branch tests for the broker-listing matchers used by phantom and stale-order settlement.

These decide whether a listed broker order is "ours". A false match takes over
somebody else's order; a false miss releases a slot while the order still works.
"""

from __future__ import annotations

import asyncio
import time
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


from hft_platform.order.adapter import (
    _AMBIGUOUS_MATCH,
    _PENDING_SENTINEL,
    _TERMINAL_BEFORE_REGISTERED,
    _PhantomClaim,
    _PhantomEntry,
)


def _record(intent: OrderIntent | None = None) -> _PhantomEntry:
    intent = intent or _intent()
    return _PhantomEntry(
        monotonic_ts=time.monotonic(),
        symbol=intent.symbol,
        created_ns=1,
        intent=intent,
        side=int(intent.side),
    )


def _listed(
    code: str = "TMFL6", action: str = "Buy", qty: int = 1, price: float = 21500.0, seq_no: str = "S1"
) -> dict[str, Any]:
    return {
        "contract": {"code": code},
        "order": {"action": action, "quantity": qty, "price": price, "seq_no": seq_no},
    }


@pytest.fixture
def matcher(adapter):
    adapter.price_codec = SimpleNamespace(scale=lambda symbol, price: int(round(price * 10_000)))
    adapter._broker_codec = None
    return adapter


def test_start_broker_lookup_does_not_spawn_second_task_while_one_runs(adapter):
    running = MagicMock()
    running.done.return_value = False
    adapter._phantom_lookup_task = running
    adapter._settle_expired_phantoms = MagicMock()

    adapter._start_broker_lookup(300.0)

    assert adapter._phantom_lookup_task is running
    adapter._settle_expired_phantoms.assert_not_called()


@pytest.mark.asyncio
async def test_start_broker_lookup_spawns_task_once_previous_one_finished(adapter):
    finished = MagicMock()
    finished.done.return_value = True
    adapter._phantom_lookup_task = finished
    adapter._settle_expired_phantoms = AsyncMock(return_value=None)

    adapter._start_broker_lookup(300.0)
    task = adapter._phantom_lookup_task
    await task

    assert task is not finished
    adapter._settle_expired_phantoms.assert_awaited_once_with(300.0)


@pytest.mark.asyncio
async def test_list_open_orders_once_none_when_client_cannot_list(adapter):
    assert adapter._open_order_lister() is None

    assert await adapter._list_open_orders_once() is None


def test_match_claimed_ordno_none_when_claim_carries_no_ordno(adapter):
    claim = _PhantomClaim(ordno="", qty=1, fill_ts_ns=0, claimed_at=1.0)

    assert adapter._match_claimed_ordno("s1:1", claim, [_listed(seq_no="")], set()) is None


def test_match_claimed_ordno_returns_the_single_trade_holding_the_ordno(adapter):
    claim = _PhantomClaim(ordno="B7", qty=1, fill_ts_ns=0, claimed_at=1.0)
    mine = _listed(seq_no="B7")
    other = _listed(seq_no="B8")

    assert adapter._match_claimed_ordno("s1:1", claim, [other, mine], set()) is mine


def test_custom_field_token_skips_map_keys_that_are_not_six_chars(adapter):
    adapter.order_id_map = {"short": "s1:1", "ABCDEF": "s1:1", "ZZZZZZ": "s1:2"}

    assert adapter._custom_field_token_for("s1:1") == "ABCDEF"
    assert adapter._custom_field_token_for("s1:3") is None


def test_custom_field_token_none_when_only_broker_ids_are_mapped(adapter):
    adapter.order_id_map = {"1234567": "s1:1", "98": "s1:1"}

    assert adapter._custom_field_token_for("s1:1") is None


def test_match_open_order_skips_other_contract_other_side_and_other_quantity(matcher):
    record = _record()
    wrong_code = _listed(code="TXFL6", seq_no="S1")
    wrong_side = _listed(action="Sell", seq_no="S2")
    wrong_qty = _listed(qty=3, seq_no="S3")
    wrong_price = _listed(price=21501.0, seq_no="S4")

    result = matcher._match_open_order("s1:1", record, [wrong_code, wrong_side, wrong_qty, wrong_price], set())

    assert result is None


def test_match_open_order_picks_the_only_order_matching_contract_side_qty_price(matcher):
    record = _record()
    mine = _listed(seq_no="S9")
    noise = [_listed(code="TXFL6", seq_no="S1"), _listed(action="Sell", seq_no="S2"), _listed(qty=3, seq_no="S3")]

    assert matcher._match_open_order("s1:1", record, [*noise, mine], set()) is mine


def test_match_open_order_two_identical_candidates_are_ambiguous(matcher):
    record = _record()

    result = matcher._match_open_order("s1:1", record, [_listed(seq_no="S1"), _listed(seq_no="S2")], set())

    assert result is _AMBIGUOUS_MATCH


def test_match_open_order_never_takes_order_bound_to_another_platform_order(matcher):
    record = _record()
    matcher.order_id_map = {"S1": "s1:99"}

    assert matcher._match_open_order("s1:1", record, [_listed(seq_no="S1")], set()) is None


def test_broker_ids_of_none_is_empty(adapter):
    assert adapter._broker_ids_of(None) == set()


def test_broker_ids_of_collects_ids_from_trade_order_and_status(adapter):
    trade = {"seq_no": "S1", "order": {"ord_no": "B1"}, "status": {"id": "I1"}}

    assert adapter._broker_ids_of(trade) == {"S1", "B1", "I1"}


@pytest.mark.parametrize(
    "placeholder",
    [None, _PENDING_SENTINEL, _TERMINAL_BEFORE_REGISTERED],
    ids=["none", "pending_sentinel", "terminal_before_registered"],
)
def test_is_broker_trade_false_for_placeholders(adapter, placeholder):
    assert adapter._is_broker_trade(placeholder) is False


def test_is_broker_trade_requires_at_least_one_broker_id(adapter):
    assert adapter._is_broker_trade({"status": {}}) is False
    assert adapter._is_broker_trade({"seq_no": "S1"}) is True


def test_match_stale_trade_none_when_platform_holds_no_broker_ids(adapter):
    assert adapter._match_stale_trade("s1:1", {"status": {}}, [_listed(seq_no="S1")]) is None


def test_match_stale_trade_requires_every_held_id(adapter):
    held = {"seq_no": "S1", "order": {"ord_no": "B1"}}
    partial = {"seq_no": "S1"}
    full = {"seq_no": "S1", "order": {"ord_no": "B1"}}

    assert adapter._match_stale_trade("s1:1", held, [partial]) is None
    assert adapter._match_stale_trade("s1:1", held, [partial, full]) is full


def test_match_stale_trade_ambiguous_when_listed_order_is_bound_elsewhere(adapter):
    held = {"seq_no": "S1"}
    adapter.order_id_map = {"S1": "s1:99"}

    assert adapter._match_stale_trade("s1:1", held, [{"seq_no": "S1"}]) is _AMBIGUOUS_MATCH
