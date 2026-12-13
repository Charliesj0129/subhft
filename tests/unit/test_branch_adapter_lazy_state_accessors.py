"""Branch tests for the lazy state accessors on skeleton OrderAdapter instances.

Tests (and half-built adapters) are created with ``__new__``, so the phantom and
stale-verify bookkeeping is created on first use. A second call must hand back
the same container, otherwise state written through the first call is lost.
"""

from __future__ import annotations

import asyncio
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


import collections

from hft_platform.order.adapter import _PhantomClaim, _StaleVerify


def _skeleton() -> OrderAdapter:
    return OrderAdapter.__new__(OrderAdapter)


def test_get_phantom_legacy_keys_creates_dict_once():
    adapter = _skeleton()

    first = adapter._get_phantom_legacy_keys()
    first["s1:1"] = (1.0, "TMFL6")

    assert first == {"s1:1": (1.0, "TMFL6")}
    assert adapter._get_phantom_legacy_keys() is first
    assert adapter._phantom_order_keys is first


def test_get_phantom_legacy_intents_creates_dict_once():
    adapter = _skeleton()
    intent = _intent()

    first = adapter._get_phantom_legacy_intents()
    first["s1:1"] = intent

    assert adapter._get_phantom_legacy_intents() is first
    assert adapter._phantom_intents == {"s1:1": intent}


def test_get_stale_verify_creates_dict_once():
    adapter = _skeleton()

    first = adapter._get_stale_verify()
    first["s1:1"] = _StaleVerify(since=1.0, recancels=0)

    assert adapter._get_stale_verify() is first
    assert adapter._stale_verify["s1:1"].recancels == 0


def test_get_forgotten_claims_creates_ordered_dict_once():
    adapter = _skeleton()

    first = adapter._get_forgotten_claims()
    first["s1:1"] = 5.0

    assert isinstance(first, collections.OrderedDict)
    assert adapter._get_forgotten_claims() is first
    assert adapter._forgotten_claims == {"s1:1": 5.0}


def test_get_expired_claims_creates_ordered_dict_once():
    adapter = _skeleton()
    claim = _PhantomClaim(ordno="B2", qty=1, fill_ts_ns=0, claimed_at=1.0)

    first = adapter._get_expired_claims()
    first["s1:1"] = claim

    assert isinstance(first, collections.OrderedDict)
    assert adapter._get_expired_claims() is first
    assert adapter._expired_claims["s1:1"] is claim


def test_lazy_accessors_return_existing_populated_container_untouched():
    adapter = _skeleton()
    seeded = {"s1:9": _StaleVerify(since=2.0, recancels=2)}
    adapter._stale_verify = seeded

    assert adapter._get_stale_verify() is seeded
    assert seeded["s1:9"].recancels == 2
