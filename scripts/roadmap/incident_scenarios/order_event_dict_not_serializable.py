"""2026-08-10: the broker's Rust order payload never reached the strategy or the WAL.

The order callback registered by the real SubscriptionManager receives an SDK order event
that implements the mapping protocol but is not a dict. The real ExecutionNormalizer and the
WAL serializer then see what the platform saw on 2026-08-10. The SDK object and the SDK
client are doubles outside the process; the callback wiring, the boundary conversion and the
normalizer are the real code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.feed_adapter.shioaji.subscription_manager import SubscriptionManager


class FakeSdkOrderEvent:
    """Mapping protocol of the 1.5.x Rust payload; deliberately not a dict subclass."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def keys(self):
        return self._data.keys()

    def values(self):
        return self._data.values()

    def items(self):
        return self._data.items()

    def get(self, key, default=None):
        return self._data.get(key, default)

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __contains__(self, key):
        return key in self._data


class FakeSdkApi:
    """Stands in for the broker SDK api object, which is outside the process."""

    def __init__(self) -> None:
        self.order_callback = None

    def set_order_callback(self, callback) -> None:
        self.order_callback = callback


def run(inputs):
    chain = _rig.Chain()
    api = FakeSdkApi()
    client = type("ClientDouble", (), {"api": api})()
    captured = {}

    def on_order(stat, payload) -> None:
        captured["payload"] = payload

    SubscriptionManager(client).set_execution_callbacks(on_order, lambda payload: None)
    sdk_event = FakeSdkOrderEvent(inputs["order_event"])
    api.order_callback("FuturesOrder", sdk_event)
    payload = captured.get("payload")
    received = payload is not None
    chain.mark("callback_payload_not_dict", received and not isinstance(payload, dict))
    normalized = None
    if received:
        normalized = ExecutionNormalizer().normalize_order(RawExecEvent(topic="order", data=payload, ingest_ts_ns=0))
    chain.mark("normalizer_drops_order_event", received and normalized is None)
    try:
        json.dumps(payload)
        serializable = True
    except TypeError:
        serializable = False
    chain.mark("wal_payload_not_serializable", not serializable)
    end_state = {"order_event_reaches_normalizer": normalized is not None, "wal_serializable": serializable}
    return chain, end_state


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain, end_state = run(inputs)
    _rig.emit(SRC, chain, end_state)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
