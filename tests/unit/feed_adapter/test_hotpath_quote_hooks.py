from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.feed_adapter.fubon.quote_runtime import FubonQuoteRuntime
from hft_platform.feed_adapter.shioaji.facade import ShioajiClientFacade
from hft_platform.feed_adapter.shioaji.quote_connection_pool import QuoteConnectionPool
from hft_platform.feed_adapter.shioaji.tick_dispatcher import TickDispatcher
from hft_platform.hotpath.assembly import HotpathBootRefused
from hft_platform.services.bootstrap import SystemBootstrapper


def test_bootstrap_wires_ingress_once_before_worker_callback():
    bootstrap = SystemBootstrapper({})
    ingress = MagicMock()
    bootstrap.hotpath_assembly = SimpleNamespace(ingest_callback=ingress)
    service = SimpleNamespace(_hotpath_ingress=None)
    legacy = MagicMock()
    dispatcher = TickDispatcher(legacy, None, quote_dispatch_async=False)
    facade = ShioajiClientFacade.__new__(ShioajiClientFacade)
    facade._client = SimpleNamespace(_tick_dispatcher=dispatcher)
    bootstrap._wire_hotpath_ingress(facade, service, "shioaji")
    payload = SimpleNamespace(code="TMFL6", close=100, volume=1)
    dispatcher.enqueue_tick("FUT", payload)
    assert ingress.call_count == 1 and service._hotpath_ingress is None
    legacy.assert_called_once_with("FUT", payload)


def test_bootstrap_wires_fubon_shadow_before_subscription():
    bootstrap = SystemBootstrapper({})
    ingress = MagicMock()
    bootstrap.hotpath_assembly = SimpleNamespace(ingest_callback=ingress)
    service = SimpleNamespace(_hotpath_ingress=None)
    client = MagicMock()
    bootstrap._wire_hotpath_ingress(client, service, "fubon")
    client.set_hotpath_ingress.assert_called_once_with(ingress)
    assert service._hotpath_ingress is None and ingress.call_count == 0


def test_pool_preserves_ingress_hook_after_facade_recreation(tmp_path, monkeypatch):
    import hft_platform.feed_adapter.shioaji.quote_connection_pool as pool_module

    path = tmp_path / "symbols.yaml"
    path.write_text("symbols: []\n")
    pool = QuoteConnectionPool.__new__(QuoteConnectionPool)
    pool._clients = [MagicMock()]
    pool._hotpath_ingress = None
    pool._num_conns = 1
    pool._config = {}
    pool._shard_paths = [str(path)]
    factory = MagicMock(side_effect=[MagicMock(), MagicMock()])
    monkeypatch.setattr(pool_module, "ShioajiClientFacade", factory)
    ingress = MagicMock()
    previous = pool._clients[0]
    pool.set_hotpath_ingress(ingress)
    previous.set_hotpath_ingress.assert_called_once_with(ingress)
    pool.create_facades()
    first = pool._clients[0]
    pool.create_facades()
    second = pool._clients[0]
    first.set_hotpath_ingress.assert_called_once_with(ingress)
    second.set_hotpath_ingress.assert_called_once_with(ingress)
    assert first is not second


def test_fubon_refuses_enforce_before_sdk_work(monkeypatch):
    monkeypatch.setenv("HFT_HOTPATH_MODE", "enforce")
    sdk = MagicMock()
    with pytest.raises(HotpathBootRefused, match="Fubon.*not ported"):
        FubonQuoteRuntime(sdk)
    assert sdk.mock_calls == []


def test_fubon_runtime_stamps_before_parse_and_taps_each_fill_once(monkeypatch):
    import hft_platform.feed_adapter.fubon.quote_runtime as runtime_module

    runtime = FubonQuoteRuntime(None)
    events = []
    runtime.register_quote_callbacks(lambda quote: events.append(("legacy", quote)), None)
    runtime.set_hotpath_ingress(lambda args, kwargs, stamp: events.append(("tap", stamp, args[0])))
    runtime._hotpath_read_tsc = lambda: events.append(("stamp",)) or 123
    parse = runtime_module._parse_message
    monkeypatch.setattr(runtime_module, "_parse_message", lambda raw: events.append(("parse",)) or parse(raw))
    runtime._on_ws_message(
        json.dumps(
            {
                "event": "data",
                "channel": "trades",
                "data": {
                    "symbol": "TMFL6",
                    "time": 1800000000000000,
                    "trades": [{"price": 100.15, "size": 1}, {"price": 100.25, "size": 2}],
                    "total": {"tradeVolume": 3},
                },
            }
        )
    )
    assert [event[0] for event in events] == ["stamp", "parse", "tap", "legacy", "tap", "legacy"]
    assert [event[1] for event in events if event[0] == "tap"] == [123, 123]
    assert [event[2]["close"] for event in events if event[0] == "tap"] == [100.15, 100.25]


def test_fubon_facade_refuses_enforce_before_sdk_construction(monkeypatch):
    import hft_platform.feed_adapter.fubon.facade as module

    monkeypatch.setenv("HFT_HOTPATH_MODE", "enforce")
    sdk = MagicMock()
    monkeypatch.setattr(module, "FubonSDK", sdk)
    factory = MagicMock(return_value=(sdk, None))
    monkeypatch.setattr(module, "build_fubon_sdk", factory)
    with pytest.raises(HotpathBootRefused, match="Fubon.*not ported"):
        module.FubonClientFacade(broker_config={"enabled": True})
    sdk.assert_not_called()
    factory.assert_not_called()


def test_fubon_book_taps_once_before_legacy_and_stale_generation_is_ignored():
    runtime = FubonQuoteRuntime(None)
    events = []
    runtime.register_quote_callbacks(None, lambda quote: events.append(("legacy", quote)))
    runtime.set_hotpath_ingress(lambda args, kwargs, stamp: events.append(("tap", stamp, args[0])))
    runtime._hotpath_read_tsc = lambda: 456
    listener = runtime._message_listener(runtime._generation)
    frame = {
        "event": "data",
        "channel": "books",
        "data": {
            "symbol": "TMFL6",
            "time": 1800000000000000,
            "bids": [{"price": 100.15, "size": 2}],
            "asks": [],
        },
    }
    listener(json.dumps(frame))
    assert [event[0] for event in events] == ["tap", "legacy"]
    assert events[0][1] == 456 and events[0][2]["bid_price"] == [100.15]
    runtime.stop()
    runtime._stopped = False
    listener(json.dumps(frame))
    assert len(events) == 2
    runtime.stop()


def test_fubon_off_skips_stamp_and_tap_helpers(monkeypatch):
    runtime = FubonQuoteRuntime(None)
    legacy = MagicMock()
    runtime.register_quote_callbacks(legacy, None)
    helper = MagicMock(side_effect=AssertionError("off helper called"))
    monkeypatch.setattr(FubonQuoteRuntime, "_stamp_callback", helper)
    monkeypatch.setattr(FubonQuoteRuntime, "_publish_quote", helper)
    runtime._on_ws_message(
        json.dumps(
            {
                "event": "data",
                "channel": "trades",
                "data": {
                    "symbol": "TMFL6",
                    "time": 1800000000000000,
                    "trades": [{"price": 100.15, "size": 1}],
                    "total": {"tradeVolume": 1},
                },
            }
        )
    )
    legacy.assert_called_once()
    helper.assert_not_called()
    assert runtime._hotpath_read_tsc is None


def test_fubon_runtime_faults_stamp_failure_and_preserves_legacy():
    runtime = FubonQuoteRuntime(None)
    owner = SimpleNamespace(_latch_current_ingress_fault=MagicMock())

    class Ingress:
        __self__ = owner

        def __call__(self, *args):
            return True

    runtime.set_hotpath_ingress(Ingress())
    runtime._hotpath_read_tsc = MagicMock(side_effect=ValueError("synthetic"))
    legacy = MagicMock()
    runtime.register_quote_callbacks(legacy, None)
    runtime._on_fubon_trade(
        {
            "symbol": "TMFL6",
            "time": 1800000000000000,
            "trades": [{"price": 100.15, "size": 1}],
            "total": {"tradeVolume": 1},
        }
    )
    owner._latch_current_ingress_fault.assert_called_once_with()
    legacy.assert_called_once()
    assert runtime.hotpath_errors == 1
