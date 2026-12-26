"""MarketDataService connect sequence, broker callback, monitor loop and alias propagation failure paths."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.observability import metrics as metrics_module
from hft_platform.services import market_data as md
from hft_platform.services._md_sharded import ShardedMDPipeline
from hft_platform.services.market_data import FeedState, MarketDataService


def make_service(client: Any = None, extra_env: dict | None = None) -> MarketDataService:
    tmp = tempfile.TemporaryDirectory()
    cfg = Path(tmp.name) / "symbols.yaml"
    cfg.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    env = {
        "HFT_FEATURE_ENGINE_ENABLED": "0",
        "SYMBOLS_CONFIG": str(cfg),
        "HFT_MONITOR_LIVE_ENABLED": "0",
    }
    env.update(extra_env or {})
    with patch.dict(os.environ, env):
        svc = MarketDataService(MagicMock(spec=RingBufferBus), asyncio.Queue(maxsize=100), client or MagicMock())
    svc._tmp = tmp
    return svc


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


def events_named(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


class FakeClient:
    def __init__(self, refuse_alias_hook: bool = False, snapshots: Any = None, snapshot_error: Exception | None = None):
        self.login = MagicMock(return_value=True)
        self.validate_symbols = MagicMock(return_value=None)
        self.subscribe_basket = MagicMock(return_value=None)
        self._refuse_alias_hook = refuse_alias_hook
        if snapshot_error is not None:
            self.fetch_snapshots = MagicMock(side_effect=snapshot_error)
        else:
            self.fetch_snapshots = MagicMock(return_value=snapshots or [])

    @property
    def on_alias_map_updated(self) -> Any:
        return None

    @on_alias_map_updated.setter
    def on_alias_map_updated(self, value: Any) -> None:
        if self._refuse_alias_hook:
            raise AttributeError("read-only client")


class TestConnectGates:
    def test_a_refusing_gate_is_counted_by_name_and_aborts_the_connect(self):
        svc = make_service()
        counter = MagicMock()
        svc.metrics_registry = SimpleNamespace(feed_connect_gate_blocked_total=counter)

        def expired_contract_gate() -> None:
            raise RuntimeError("contract expired")

        svc._post_connect_gates.append(expired_contract_gate)

        with capture_logs() as logs, pytest.raises(RuntimeError, match="contract expired"):
            svc._run_connect_gates()

        counter.labels.assert_called_once_with(gate="expired_contract_gate")
        assert events_named(logs, "connect_gate_blocked")[0]["error_type"] == "RuntimeError"

    def test_a_broken_gate_counter_does_not_hide_the_refusal(self):
        svc = make_service()
        counter = MagicMock()
        counter.labels.side_effect = ValueError("bad label")
        svc.metrics_registry = SimpleNamespace(feed_connect_gate_blocked_total=counter)

        def gate() -> None:
            raise RuntimeError("blocked")

        svc._post_connect_gates.append(gate)

        with capture_logs() as logs, pytest.raises(RuntimeError, match="blocked"):
            svc._run_connect_gates()

        assert [e["error"] for e in events_named(logs, "connect_gate_metric_failed")] == ["bad label"]

    def test_a_refusal_without_a_gate_counter_still_propagates(self):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace()
        svc._post_connect_gates.append(MagicMock(side_effect=RuntimeError("blocked"), __name__="mock_gate"))

        with pytest.raises(RuntimeError, match="blocked"):
            svc._run_connect_gates()


class TestConnectSequence:
    @pytest.mark.asyncio
    async def test_a_refusing_gate_leaves_the_feed_disconnected_and_never_subscribes(self):
        client = FakeClient()
        svc = make_service(client)
        svc._post_connect_gates.append(MagicMock(side_effect=RuntimeError("blocked"), __name__="gate"))

        await svc._connect_sequence()

        assert svc.state == FeedState.DISCONNECTED
        client.subscribe_basket.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_snapshot_fetch_does_not_stop_the_feed_from_connecting(self):
        client = FakeClient(snapshot_error=TimeoutError("snapshot timeout"))
        svc = make_service(client)

        with capture_logs() as logs:
            await svc._connect_sequence()

        assert svc.state == FeedState.CONNECTED
        assert [e["error"] for e in events_named(logs, "Snapshot fetch failed; continuing")] == ["snapshot timeout"]
        client.subscribe_basket.assert_called_once()

    @pytest.mark.asyncio
    async def test_snapshots_are_skipped_when_the_normalizer_cannot_read_them(self):
        client = FakeClient(snapshots=[{"code": "A"}, {"code": "B"}])
        svc = make_service(client)
        svc.normalizer = SimpleNamespace()
        svc._publish_events = MagicMock()

        with capture_logs() as logs:
            await svc._connect_sequence()

        assert svc.state == FeedState.CONNECTED
        assert len(events_named(logs, "Normalizer does not implement normalize_snapshot; skipping snapshot")) == 1
        svc._publish_events.assert_not_called()

    @pytest.mark.asyncio
    async def test_snapshots_are_published_and_a_bad_one_is_skipped(self):
        client = FakeClient(snapshots=["empty", "good", "bad"])
        svc = make_service(client)
        event = SimpleNamespace(symbol="2330")

        def normalize(snapshot: str) -> Any:
            if snapshot == "empty":
                return None
            if snapshot == "bad":
                raise ValueError("unreadable snapshot")
            return event

        svc.normalizer = SimpleNamespace(normalize_snapshot=normalize)
        svc.lob = SimpleNamespace(process_event=lambda e: "stats")
        svc._maybe_update_features = lambda e, stats: None
        svc._publish_events = MagicMock()

        with capture_logs() as logs:
            await svc._connect_sequence()

        svc._publish_events.assert_called_once_with(event, "stats", None)
        assert [e["error"] for e in events_named(logs, "Snapshot normalize failed; skipping")] == [
            "unreadable snapshot"
        ]
        assert svc.state == FeedState.CONNECTED

    @pytest.mark.asyncio
    async def test_a_client_that_rejects_the_alias_callback_still_connects_and_runs_the_hooks(self):
        client = FakeClient(refuse_alias_hook=True)
        svc = make_service(client)
        calls: list[str] = []

        def failing_hook() -> None:
            raise RuntimeError("hook broke")

        svc._post_connect_hooks.extend([lambda: calls.append("ok"), failing_hook])

        with capture_logs() as logs:
            await svc._connect_sequence()

        assert svc.state == FeedState.CONNECTED
        assert calls == ["ok"]
        assert len(events_named(logs, "post_connect_hook_failed")) == 1
        assert events_named(logs, "post_connect_hooks_ran")[-1]["succeeded"] == 1


class TestCallClient:
    @pytest.mark.asyncio
    async def test_a_synchronous_connect_flag_runs_the_call_inline_and_awaits_a_coroutine_result(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_SYNC_CONNECT", "1")
        svc = make_service()

        async def coroutine_func(value: int) -> int:
            return value + 1

        def plain_func(value: int) -> int:
            return value * 2

        assert await svc._call_client(coroutine_func, 1) == 2
        assert await svc._call_client(plain_func, 4) == 8

    @pytest.mark.asyncio
    async def test_a_mocked_coroutine_function_is_awaited(self):
        svc = make_service()

        assert await svc._call_client(AsyncMock(return_value="done")) == "done"

    @pytest.mark.asyncio
    async def test_a_real_blocking_function_runs_in_a_worker_thread(self, monkeypatch):
        monkeypatch.delenv("HFT_MD_SYNC_CONNECT", raising=False)
        svc = make_service()
        loop_thread = __import__("threading").get_ident()

        def which_thread() -> int:
            return __import__("threading").get_ident()

        assert await svc._call_client(which_thread) != loop_thread


class TestAliasPropagation:
    def test_without_symbol_metadata_the_alias_map_is_empty(self):
        svc = make_service()
        svc.symbol_metadata = None
        ran: list[int] = []
        svc._post_connect_hooks.append(lambda: ran.append(1))

        assert svc._propagate_alias_map(trigger="test", force_hooks=True) == 0
        assert ran == [1]

    @pytest.mark.parametrize("variant", ["no_registry", "no_gauges", "registry_raises"])
    def test_alias_coverage_metrics_are_best_effort(self, monkeypatch, variant):
        svc = make_service()
        svc.client.alias_to_actual = {"TXFR1": "TXFA6"}

        def get_metrics() -> Any:
            if variant == "registry_raises":
                raise RuntimeError("registry gone")
            return None if variant == "no_registry" else SimpleNamespace()

        monkeypatch.setattr(metrics_module, "get_metrics", get_metrics)

        assert svc._propagate_alias_map(trigger="test") == 1

    def test_the_coverage_ratio_is_undefined_not_full_when_nothing_resolved(self, monkeypatch):
        svc = make_service()
        svc.client.alias_to_actual = {}
        size = MagicMock()
        ratio = MagicMock()
        monkeypatch.setattr(
            metrics_module,
            "get_metrics",
            lambda: SimpleNamespace(alias_map_size=size, alias_resolution_coverage_ratio=ratio),
        )

        svc._propagate_alias_map(trigger="test")

        size.set.assert_called_once_with(0)
        assert ratio.set.call_args.args[0] != ratio.set.call_args.args[0]

    def test_an_alias_less_runtime_resolution_is_not_logged(self):
        svc = make_service()
        svc.client.contracts_runtime = SimpleNamespace(resolve_symbol_aliases=lambda: {})

        with capture_logs() as logs:
            svc._resolve_aliases_eager()

        assert events_named(logs, "alias_eager_resolve") == []


class TestSymbolTickTracking:
    def test_a_symbol_latched_by_another_worker_while_waiting_is_not_counted_again(self):
        svc = make_service()

        class RacingLock:
            def __enter__(self) -> "RacingLock":
                svc._ever_active_symbols.add("2330")
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

        svc._shared_state_lock = RacingLock()

        svc._update_symbol_tick_inline(SimpleNamespace(symbol="2330"))

        assert svc._event_counts.get("2330") is None
        assert "2330" in svc._symbol_last_tick

    @pytest.mark.asyncio
    async def test_the_legacy_path_records_the_tick_time_on_a_background_task(self):
        svc = make_service()
        svc._symbol_tick_inline = False
        before = time.monotonic()

        svc._update_symbol_tick_inline(SimpleNamespace(symbol="2330"))
        await asyncio.gather(*list(svc._background_tasks))

        assert svc._symbol_last_tick["2330"] >= before


class TestCallback:
    def wired(self) -> MarketDataService:
        svc = make_service()
        svc.loop = MagicMock()
        return svc

    def test_a_failing_hotpath_ingress_latches_the_fault_and_still_forwards_the_quote(self):
        svc = self.wired()
        svc._hotpath_ingress = MagicMock(side_effect=RuntimeError("ingress broke"))
        svc._hotpath_read_tsc = lambda: 5
        svc._hotpath_fault = MagicMock(side_effect=RuntimeError("latch broke"))

        with capture_logs() as logs:
            svc._on_shioaji_event("TAIFEX", {"code": "TXF"})

        names = [e["event"] for e in logs]
        assert "hotpath_direct_fault_latch_failed" in names
        assert "hotpath_direct_ingress_failed" in names
        svc.loop.call_soon_threadsafe.assert_called_once_with(svc._enqueue_raw, "TAIFEX", {"code": "TXF"})

    def test_a_failing_hotpath_ingress_without_a_fault_latch_is_only_logged(self):
        svc = self.wired()
        svc._hotpath_ingress = MagicMock(side_effect=RuntimeError("ingress broke"))
        svc._hotpath_read_tsc = lambda: 5
        svc._hotpath_fault = None

        with capture_logs() as logs:
            svc._on_shioaji_event({"code": "TXF"})

        assert [e["event"] for e in logs if e["log_level"] == "error"] == ["hotpath_direct_ingress_failed"]

    def test_an_explicit_none_exchange_keyword_is_accepted(self):
        svc = self.wired()

        svc._on_shioaji_event(exchange=None)

        svc.loop.call_soon_threadsafe.assert_not_called()

    def test_a_callback_that_fast_parsing_rejects_falls_back_to_its_last_positional_argument(self):
        svc = self.wired()
        named = SimpleNamespace(name="TAIFEX")

        svc._on_shioaji_event(named, "junk")

        svc.loop.call_soon_threadsafe.assert_called_once_with(svc._enqueue_raw, named, "junk")

    def test_market_data_buried_among_four_arguments_is_found_by_the_fallback_scan(self):
        svc = self.wired()
        quote = {"code": "TXF"}

        svc._on_shioaji_event(1, quote, 2, 3)

        svc.loop.call_soon_threadsafe.assert_called_once_with(svc._enqueue_raw, None, quote)

    def test_a_registry_without_the_parse_metric_still_forwards_the_quote(self):
        svc = self.wired()
        svc.metrics_registry = SimpleNamespace()
        svc._md_callback_parse_metrics_every = 1

        svc._on_shioaji_event({"code": "A"})

        svc.loop.call_soon_threadsafe.assert_called_once()

    def test_a_single_unrecognised_argument_is_forwarded_as_is(self):
        svc = self.wired()

        svc._on_shioaji_event(5)

        svc.loop.call_soon_threadsafe.assert_called_once_with(svc._enqueue_raw, None, 5)

    def test_a_callback_with_nothing_to_parse_is_counted_as_a_parse_miss_and_warned_when_raw_logging(self):
        svc = self.wired()
        svc.log_raw = True
        counter = MagicMock()
        svc._cb_drop_parse_miss = counter

        with capture_logs() as logs:
            svc._on_shioaji_event()

        counter.inc.assert_called_once_with()
        assert len(events_named(logs, "Could not parse msg from callback args")) == 1
        svc.loop.call_soon_threadsafe.assert_not_called()

    def test_a_parse_miss_without_a_counter_is_silent(self):
        svc = self.wired()
        svc._cb_drop_parse_miss = None

        svc._on_shioaji_event()

        svc.loop.call_soon_threadsafe.assert_not_called()

    def test_parse_result_metrics_are_sampled_cached_and_failure_proof(self):
        svc = self.wired()
        child = MagicMock()
        registry = SimpleNamespace(market_data_callback_parse_total=MagicMock())
        registry.market_data_callback_parse_total.labels.return_value = child
        svc.metrics_registry = registry
        svc._md_callback_parse_metrics_every = 1

        svc._on_shioaji_event({"code": "A"})
        svc._on_shioaji_event({"code": "B"})

        registry.market_data_callback_parse_total.labels.assert_called_once_with(result="fast")
        assert child.inc.call_count == 2

        child.inc.side_effect = RuntimeError("metric failed")
        svc._on_shioaji_event({"code": "C"})

        assert svc.loop.call_soon_threadsafe.call_count == 3

    def test_a_missing_event_loop_is_counted_and_reported(self):
        svc = make_service()
        counter = MagicMock()
        svc._cb_drop_loop_missing = counter

        with capture_logs() as logs:
            svc._on_shioaji_event({"code": "A"})

        counter.inc.assert_called_once_with()
        assert [e["event"] for e in logs if e["log_level"] == "error"] == ["Callback loop missing"]

    def test_a_missing_event_loop_without_a_counter_is_still_reported(self):
        svc = make_service()
        svc._cb_drop_loop_missing = None

        with capture_logs() as logs:
            svc._on_shioaji_event({"code": "A"})

        assert "Callback loop missing" in [e["event"] for e in logs]

    @pytest.mark.parametrize("with_counter", [True, False])
    def test_a_loop_that_rejects_the_callback_is_counted_with_the_crash_signature(self, with_counter):
        svc = self.wired()
        svc.loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
        counter = MagicMock()
        svc._cb_drop_callback_error = counter if with_counter else None
        svc._record_shioaji_crash_signature = MagicMock()

        with capture_logs() as logs:
            svc._on_shioaji_event({"code": "A"})

        svc._record_shioaji_crash_signature.assert_called_once_with("Event loop is closed", context="md_callback")
        assert counter.inc.call_count == (1 if with_counter else 0)
        assert [e["error"] for e in events_named(logs, "shioaji_callback_error")] == ["Event loop is closed"]

    def test_a_sharded_pipeline_receives_the_parsed_quote_directly(self):
        svc = self.wired()
        shards = object.__new__(ShardedMDPipeline)
        shards.offer = MagicMock()
        svc._md_shards = shards

        svc._on_shioaji_event("TAIFEX", {"code": "A"})

        shards.offer.assert_called_once_with({"code": "A"}, 0)
        svc.loop.call_soon_threadsafe.assert_not_called()


class TestMonitorLoop:
    async def run_one_pass(self, svc: MarketDataService, monkeypatch) -> None:
        svc.running = True
        svc._run_monitor_reconnect_checks = AsyncMock()

        async def sleep(seconds: float) -> None:
            svc.running = False

        monkeypatch.setattr(md, "asyncio", patched_module(asyncio, sleep=sleep))
        await svc._monitor_loop()

    @pytest.mark.asyncio
    async def test_a_pass_resets_the_rate_window_and_checks_for_reconnects(self, monkeypatch):
        svc = make_service()
        svc.metrics["count"] = 50
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: False)

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        assert svc.metrics["count"] == 0
        assert events_named(logs, "Metrics")[0]["state"] == svc.state
        svc._run_monitor_reconnect_checks.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_changed_symbol_config_is_reloaded_into_the_client(self, monkeypatch):
        svc = make_service()
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: True, meta={"A": 1, "B": 2})

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        svc.client.reload_symbols.assert_called_once_with()
        assert events_named(logs, "Symbols config reloaded")[0]["count"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message", "reason"),
        [("subscription count exceeds limit", "exceeds_limit"), ("socket reset", "other")],
    )
    async def test_a_failed_symbol_reload_raises_a_critical_alert_with_the_limit(self, monkeypatch, message, reason):
        svc = make_service()
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: True, meta={})
        svc.client.reload_symbols.side_effect = RuntimeError(message)
        svc.client.symbols = ["A", "B", "C"]
        svc.client.MAX_SUBSCRIPTIONS_PER_CLIENT = 200
        svc._notification_dispatcher = SimpleNamespace(notify_symbol_reload_failed=AsyncMock())

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        svc._notification_dispatcher.notify_symbol_reload_failed.assert_awaited_once_with(
            reason=reason, count=3, limit=200
        )
        assert events_named(logs, "Symbol reload failed")[0]["severity"] == "critical"

    @pytest.mark.asyncio
    async def test_a_dispatcher_that_cannot_deliver_the_alert_does_not_stop_the_monitor(self, monkeypatch):
        svc = make_service()
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: True, meta={})
        svc.client.reload_symbols.side_effect = RuntimeError("socket reset")
        svc._notification_dispatcher = SimpleNamespace(
            notify_symbol_reload_failed=AsyncMock(side_effect=ConnectionError("telegram down"))
        )

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        assert len(events_named(logs, "symbol_reload_alert_dispatch_failed")) == 1

    @pytest.mark.asyncio
    async def test_a_failed_reload_without_a_dispatcher_is_only_logged(self, monkeypatch):
        svc = make_service()
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: True, meta={})
        svc.client.reload_symbols.side_effect = RuntimeError("socket reset")

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        assert len(events_named(logs, "Symbol reload failed")) == 1

    @pytest.mark.asyncio
    async def test_a_dispatcher_without_the_alert_method_is_ignored(self, monkeypatch):
        svc = make_service()
        svc.symbol_metadata = SimpleNamespace(reload_if_changed=lambda: True, meta={})
        svc.client.reload_symbols.side_effect = RuntimeError("socket reset")
        svc._notification_dispatcher = SimpleNamespace()

        with capture_logs() as logs:
            await self.run_one_pass(svc, monkeypatch)

        assert len(events_named(logs, "Symbol reload failed")) == 1
