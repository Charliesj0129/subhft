"""LocalIntentChannel: TTL-expiry callback fan-out and envelope introspection on odd inputs."""

from __future__ import annotations

import asyncio

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, Side
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel, TypedIntentEnvelope


def _intent(intent_id: int, key: str, strategy_id: str = "s1") -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol="TSE:2330",
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=1_000_000,
        qty=1,
        tif=TIF.LIMIT,
        idempotency_key=key,
    )


def _typed_frame(intent_type: int = int(IntentType.NEW), strategy_id: str = "s1", key: str = "k") -> tuple:
    return (
        "typed_intent_v1",
        7,
        strategy_id,
        "TSE:2330",
        intent_type,
        int(Side.BUY),
        1_000_000,
        1,
        int(TIF.LIMIT),
        "",
        0,
        0,
        "",
        "",
        key,
        0,
        0,
        "LMT",
    )


def _stale(intent_id: int, key: str) -> IntentEnvelope:
    return IntentEnvelope(intent=_intent(intent_id, key), enqueued_ns=0, ack_token=key)


@pytest.mark.asyncio
async def test_expired_envelope_reaches_registered_callback_before_next_live_one():
    seen: list[object] = []
    channel = LocalIntentChannel(maxsize=8, ttl_ms=5000, on_ttl_expired=seen.append)
    stale = _stale(1, "stale")
    channel._queue.put_nowait(stale)
    channel.submit_nowait(_intent(2, "fresh"))

    received = await asyncio.wait_for(channel.receive(), timeout=1.0)

    assert received.ack_token == "fresh"
    assert seen == [stale]
    assert list(channel.dlq) == [stale]


@pytest.mark.asyncio
async def test_expired_typed_envelope_is_handed_to_callback_unmaterialized():
    seen: list[object] = []
    channel = LocalIntentChannel(maxsize=8, ttl_ms=5000, on_ttl_expired=seen.append)
    stale = TypedIntentEnvelope(payload=_typed_frame(key="old"), enqueued_ns=0, ack_token="old")
    channel._queue.put_nowait(stale)
    channel.submit_nowait(_intent(2, "fresh"))

    received = await asyncio.wait_for(channel.receive_raw(), timeout=1.0)

    assert received.ack_token == "fresh"
    assert len(seen) == 1
    assert seen[0] is stale
    assert channel.dlq_size() == 1


@pytest.mark.asyncio
async def test_callback_failure_does_not_block_delivery_of_next_live_envelope():
    calls: list[str] = []

    def _boom(envelope: object) -> None:
        calls.append(envelope.ack_token)
        raise RuntimeError("callback exploded")

    channel = LocalIntentChannel(maxsize=8, ttl_ms=5000, on_ttl_expired=_boom)
    channel._queue.put_nowait(_stale(1, "stale-1"))
    channel._queue.put_nowait(_stale(2, "stale-2"))
    channel.submit_nowait(_intent(3, "fresh"))

    received = await asyncio.wait_for(channel.receive(), timeout=1.0)

    assert received.ack_token == "fresh"
    assert calls == ["stale-1", "stale-2"]
    assert channel.dlq_size() == 2


@pytest.mark.asyncio
async def test_set_on_ttl_expired_replaces_and_clears_callback():
    first: list[object] = []
    second: list[object] = []
    channel = LocalIntentChannel(maxsize=8, ttl_ms=5000, on_ttl_expired=first.append)
    channel.set_on_ttl_expired(second.append)
    channel._queue.put_nowait(_stale(1, "a"))
    channel.submit_nowait(_intent(2, "live-1"))
    await asyncio.wait_for(channel.receive(), timeout=1.0)

    channel.set_on_ttl_expired(None)
    channel._queue.put_nowait(_stale(3, "b"))
    channel.submit_nowait(_intent(4, "live-2"))
    received = await asyncio.wait_for(channel.receive(), timeout=1.0)

    assert first == []
    assert [env.ack_token for env in second] == ["a"]
    assert received.ack_token == "live-2"
    assert channel.dlq_size() == 2


def test_envelope_intent_type_is_none_for_unknown_envelope_object():
    assert LocalIntentChannel.envelope_intent_type(object()) is None


def test_envelope_intent_type_reads_typed_payload_slot():
    envelope = TypedIntentEnvelope(payload=_typed_frame(int(IntentType.CANCEL)), enqueued_ns=0, ack_token="t")

    assert LocalIntentChannel.envelope_intent_type(envelope) is IntentType.CANCEL


def test_envelope_intent_type_is_none_for_typed_payload_too_short_to_carry_it():
    envelope = TypedIntentEnvelope(payload=("typed_intent_v1", 1, "s1", "SYM"), enqueued_ns=0, ack_token="t")

    assert LocalIntentChannel.envelope_intent_type(envelope) is None


def test_envelope_intent_type_is_none_for_out_of_range_typed_code():
    envelope = TypedIntentEnvelope(payload=_typed_frame(intent_type=99), enqueued_ns=0, ack_token="t")

    assert LocalIntentChannel.envelope_intent_type(envelope) is None


def test_envelope_strategy_id_is_empty_for_unknown_envelope_object():
    assert LocalIntentChannel.envelope_strategy_id(object()) == ""


def test_envelope_strategy_id_reads_typed_payload_slot():
    envelope = TypedIntentEnvelope(payload=_typed_frame(strategy_id="maker_a"), enqueued_ns=0, ack_token="t")

    assert LocalIntentChannel.envelope_strategy_id(envelope) == "maker_a"


def test_envelope_strategy_id_is_empty_for_typed_payload_too_short_to_carry_it():
    envelope = TypedIntentEnvelope(payload=("typed_intent_v1", 1), enqueued_ns=0, ack_token="t")

    assert LocalIntentChannel.envelope_strategy_id(envelope) == ""


def test_envelope_strategy_id_reads_untyped_envelope_intent():
    envelope = IntentEnvelope(intent=_intent(1, "k", strategy_id="maker_b"), enqueued_ns=0, ack_token="k")

    assert LocalIntentChannel.envelope_strategy_id(envelope) == "maker_b"
