"""A partial dedup recovery cannot authorize risk-increasing orders."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.gateway.channel import IntentEnvelope, LocalIntentChannel
from hft_platform.gateway.dedup import IdempotencyStore
from hft_platform.gateway.exposure import ExposureStore
from hft_platform.gateway.policy import GatewayPolicy
from hft_platform.gateway.service import GatewayService


@pytest.mark.parametrize(
    "bad_row",
    [
        b"broken\n",
        b"\n",
        b"[]\n",
        b'{"key":""}\n',
        b'{"key":"x","approved":"false"}\n',
        b'{"key":"x","approved":true,"reason_code":"OK","cmd_id":1}',
        b'{"key":"known","approved":false,"reason_code":"X","cmd_id":2}\n',
    ],
)
def test_dedup_invalid_snapshot_refuses_new_keys_and_preserves_evidence(tmp_path, bad_row):
    path = tmp_path / "dedup.jsonl"
    original = b'{"key":"known","approved":true,"reason_code":"OK","cmd_id":1}\n' + bad_row
    path.write_bytes(original)
    store = IdempotencyStore(window_size=10, persist_enabled=True, persist_path=str(path))
    store.load()

    assert store.check_or_reserve_protected("known").approved is True
    assert store.check_or_reserve_protected("missing").reason_code == "DEDUP_CAPACITY"
    assert store.check_or_reserve("other").reason_code == "DEDUP_CAPACITY"
    store.persist()
    assert path.read_bytes() == original


def test_dedup_unreadable_snapshot_refuses_new_keys(tmp_path):
    path = tmp_path / "dedup.jsonl"
    path.write_bytes(b"opaque\n")
    store = IdempotencyStore(window_size=10, persist_enabled=True, persist_path=str(path))
    with patch("builtins.open", side_effect=PermissionError("denied")):
        store.load()
    assert store.check_or_reserve_protected("missing").reason_code == "DEDUP_CAPACITY"


def test_dedup_recovery_refusal_survives_reload(tmp_path):
    path = tmp_path / "dedup.jsonl"
    path.write_bytes(b"corrupt\n")
    store = IdempotencyStore(window_size=10, persist_enabled=True, persist_path=str(path))
    store.load()
    path.write_bytes(b'{"key":"known","approved":true,"reason_code":"OK","cmd_id":1}\n')
    store.load()
    assert store.check_or_reserve_protected("known").approved is True
    assert store.check_or_reserve_protected("missing").reason_code == "DEDUP_CAPACITY"


def test_dedup_read_error_after_partial_load_refuses_new_keys(tmp_path):
    path = tmp_path / "dedup.jsonl"

    class PartialReader:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def __iter__(self):
            yield b'{"key":"known","approved":true,"reason_code":"OK","cmd_id":1}\n'
            raise FileNotFoundError("read interrupted")

    store = IdempotencyStore(window_size=10, persist_enabled=True, persist_path=str(path))
    with patch("builtins.open", return_value=PartialReader()):
        store.load()
    assert store.check_or_reserve_protected("known").approved is True
    assert store.check_or_reserve_protected("missing").reason_code == "DEDUP_CAPACITY"


@pytest.mark.asyncio
@pytest.mark.parametrize("keyed", [True, False])
async def test_gateway_corrupt_snapshot_blocks_new_but_allows_cancel(tmp_path, keyed):
    path = tmp_path / "dedup.jsonl"
    path.write_bytes(b"corrupt\n")
    dedup = IdempotencyStore(window_size=10, persist_enabled=True, persist_path=str(path))
    dedup.load()
    dispatched = []

    class Risk:
        def evaluate(self, intent):
            return SimpleNamespace(approved=True, intent=intent)

        def create_command(self, intent):
            return SimpleNamespace(cmd_id=intent.intent_id, intent=intent)

    class Adapter:
        async def execute(self, cmd):
            dispatched.append(cmd.intent.intent_type)
            return True

    policy = GatewayPolicy()
    policy._startup_holdoff_until = 0
    service = GatewayService(
        channel=LocalIntentChannel(maxsize=4),
        risk_engine=Risk(),
        order_adapter=Adapter(),
        exposure_store=ExposureStore(),
        dedup_store=dedup,
        storm_guard=SimpleNamespace(state=StormGuardState.NORMAL),
        policy=policy,
        rejection_sink=asyncio.Queue(),
    )
    service._metrics_enabled = False
    for intent_type in (IntentType.NEW, IntentType.AMEND, IntentType.CANCEL, IntentType.FORCE_FLAT):
        intent = OrderIntent(
            intent_id=int(intent_type) + 1,
            strategy_id="s",
            symbol="TX",
            intent_type=intent_type,
            side=Side.BUY,
            price=1_000_000,
            qty=1,
            idempotency_key=f"key-{intent_type}" if keyed else "",
        )
        await service._process_envelope(IntentEnvelope(intent=intent, enqueued_ns=0, ack_token="test"))
    assert dispatched == [IntentType.CANCEL, IntentType.FORCE_FLAT]
    assert service._rejection_sink.qsize() == 1
    released = service._rejection_sink.get_nowait()
    assert (released.intent_id, released.reason_code, released.side) == (1, "DEDUP_CAPACITY", Side.BUY)
