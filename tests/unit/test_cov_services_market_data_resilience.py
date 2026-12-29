"""MarketDataService recording fallbacks, raw-queue drop escalation, reconnect resets, feed-gap health and session windows."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from structlog.testing import capture_logs

from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.events import TickEvent
from hft_platform.services import market_data as md
from hft_platform.services._md_sharded import ShardedMDPipeline
from hft_platform.services.market_data import FeedState, MarketDataService

TAIPEI = ZoneInfo("Asia/Taipei")


def make_service(client: Any = None) -> MarketDataService:
    tmp = tempfile.TemporaryDirectory()
    cfg = Path(tmp.name) / "symbols.yaml"
    cfg.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    env = {"HFT_FEATURE_ENGINE_ENABLED": "0", "SYMBOLS_CONFIG": str(cfg), "HFT_MONITOR_LIVE_ENABLED": "0"}
    with patch.dict(os.environ, env):
        svc = MarketDataService(MagicMock(spec=RingBufferBus), asyncio.Queue(maxsize=10), client or MagicMock())
    svc._tmp = tmp
    return svc


def tick() -> TickEvent:
    return TickEvent(meta=None, symbol="2330", price=5_000_000, volume=1)


def patched_module(module: Any, **overrides: Any) -> SimpleNamespace:
    return SimpleNamespace(**{**vars(module), **overrides})


def events_named(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


def frozen_dt(fixed: dt.datetime) -> SimpleNamespace:
    class FixedDateTime(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> dt.datetime:
            return fixed

    return patched_module(dt, datetime=FixedDateTime)


class RacingDict(dict):
    def __iter__(self):
        raise RuntimeError("dictionary changed size during iteration")

    def keys(self):
        raise RuntimeError("dictionary changed size during iteration")


class RacingIterable:
    def __iter__(self):
        raise RuntimeError("Set changed size during iteration")


def recording_service(queue: asyncio.Queue | None) -> MarketDataService:
    svc = make_service()
    svc.recorder_queue = queue
    svc._record_direct = True
    svc._map_event_to_record = lambda event, meta, codec: ("market_data", {"x": 1})
    svc._md_wal_fallback_write = MagicMock()
    return svc


class TestWalFallbackWrite:
    @pytest.mark.asyncio
    async def test_only_every_nth_overflow_event_is_written_to_the_wal(self):
        writer = SimpleNamespace(write=AsyncMock())
        svc = make_service()
        svc._wal_writer = writer
        svc._wal_fallback_sample_rate = 3
        metric = MagicMock()
        svc.metrics_registry = SimpleNamespace(recorder_md_wal_fallback_total=metric)

        for index in range(6):
            svc._md_wal_fallback_write("market_data", {"n": index})
        await asyncio.sleep(0)

        assert [call.args for call in writer.write.await_args_list] == [
            ("market_data", [{"n": 2}]),
            ("market_data", [{"n": 5}]),
        ]
        assert metric.inc.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registry", [None, SimpleNamespace()])
    async def test_the_wal_write_does_not_need_a_fallback_metric(self, registry):
        writer = SimpleNamespace(write=AsyncMock())
        svc = make_service()
        svc._wal_writer = writer
        svc._wal_fallback_sample_rate = 1
        svc.metrics_registry = registry

        svc._md_wal_fallback_write("market_data", {"n": 1})
        await asyncio.sleep(0)

        writer.write.assert_awaited_once_with("market_data", [{"n": 1}])

    def test_without_a_wal_writer_nothing_is_attempted(self):
        svc = make_service()
        svc._wal_writer = None

        svc._md_wal_fallback_write("market_data", {"n": 1})

        assert svc._wal_fallback_count == 0

    @pytest.mark.asyncio
    async def test_a_writer_that_fails_synchronously_is_logged_and_never_raised(self):
        svc = make_service()
        svc._wal_writer = SimpleNamespace(write=MagicMock(side_effect=OSError("disk gone")))
        svc._wal_fallback_sample_rate = 1

        with capture_logs() as logs:
            svc._md_wal_fallback_write("market_data", {"n": 1})

        assert [e["error"] for e in events_named(logs, "md_wal_fallback_failed")] == ["disk gone"]

    @pytest.mark.asyncio
    async def test_an_asynchronous_wal_failure_is_reported_when_the_future_completes(self):
        svc = make_service()
        svc._wal_writer = SimpleNamespace(write=AsyncMock(side_effect=OSError("disk full")))
        svc._wal_fallback_sample_rate = 1

        with capture_logs() as logs:
            svc._md_wal_fallback_write("market_data", {"n": 1})
            await asyncio.sleep(0.01)

        assert [e["exc_type"] for e in events_named(logs, "md_wal_fallback_write_error")] == ["OSError"]


class TestRecordDirectEvent:
    def test_leaving_degraded_mode_resumes_recording_without_a_gauge(self):
        svc = recording_service(asyncio.Queue(maxsize=10))
        svc._record_degraded = True
        svc._record_degraded_since = time.monotonic() - 5
        svc._record_degrade_last_check = 0.0
        svc._record_degrade_check_s = 1.0
        svc._record_degraded_drops = 4
        svc._recorder_degraded_gauge = None

        with capture_logs() as logs:
            svc._record_direct_event(tick())

        assert svc._record_degraded is False
        assert events_named(logs, "Recorder queue recovered, exiting degraded mode")[0]["drops_during_degraded"] == 4
        assert svc.recorder_queue.get_nowait() == {"topic": "market_data", "data": {"x": 1}}

    def test_a_full_queue_drops_to_the_wal_and_enters_degraded_mode_without_metrics(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("occupied")
        svc = recording_service(queue)
        svc._record_drop_on_full = True
        svc._record_degrade_threshold = 1
        svc._record_degraded = False
        svc.metrics_registry = None
        svc._recorder_degraded_gauge = None
        svc._recorder_degraded_counter = None

        with capture_logs() as logs:
            svc._record_direct_event(tick())

        assert svc._record_degraded is True
        assert svc._recorder_dropped_count == 1
        svc._md_wal_fallback_write.assert_called_once_with("market_data", {"x": 1})
        assert len(events_named(logs, "Recorder queue overflow: entering degraded mode")) == 1

    def test_a_full_queue_updates_the_degraded_gauge_and_counter_when_present(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("occupied")
        svc = recording_service(queue)
        svc._record_drop_on_full = True
        svc._record_degrade_threshold = 1
        svc._record_degraded = False
        svc.metrics_registry = SimpleNamespace(recorder_direct_drops_total=MagicMock())
        svc._recorder_degraded_gauge = MagicMock()
        svc._recorder_degraded_counter = MagicMock()

        svc._record_direct_event(tick())

        svc._recorder_degraded_gauge.set.assert_called_once_with(1)
        svc._recorder_degraded_counter.inc.assert_called_once_with()
        svc.metrics_registry.recorder_direct_drops_total.inc.assert_called_once_with()

    def test_a_full_queue_below_the_degrade_threshold_keeps_recording_active(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        queue.put_nowait("occupied")
        svc = recording_service(queue)
        svc._record_drop_on_full = True
        svc._record_degrade_threshold = 5
        svc._record_degraded = False

        svc._record_direct_event(tick())

        assert svc._record_degraded is False
        assert svc._recorder_dropped_count == 1

    @pytest.mark.asyncio
    async def test_when_too_many_puts_are_pending_the_event_is_dropped_and_counted(self):
        svc = recording_service(asyncio.Queue(maxsize=10))
        svc._record_drop_on_full = False
        svc._record_pending_puts = svc._record_pending_puts_max
        svc.metrics_registry = None

        svc._record_direct_event(tick())

        assert svc._recorder_dropped_count == 1
        assert svc.recorder_queue.empty()

    @pytest.mark.asyncio
    async def test_an_awaited_put_releases_its_pending_slot_even_without_a_queue(self):
        svc = make_service()
        svc.recorder_queue = None
        svc._record_pending_puts = 1

        await svc._record_put_with_tracking("market_data", {"x": 1})

        assert svc._record_pending_puts == 0

    @pytest.mark.asyncio
    async def test_an_awaited_put_releases_its_pending_slot_after_delivery(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        svc = make_service()
        svc.recorder_queue = queue
        svc._record_pending_puts = 1

        await svc._record_put_with_tracking("market_data", {"x": 1})

        assert svc._record_pending_puts == 0
        assert queue.get_nowait() == {"topic": "market_data", "data": {"x": 1}}


class TestRawDropEscalation:
    def escalating(self) -> tuple[MarketDataService, MagicMock]:
        svc = make_service()
        guard = MagicMock()
        svc._storm_guard = guard
        svc._raw_drop_halt_threshold = 100
        svc._raw_drop_degrade_threshold = 10
        svc._raw_drop_window_threshold = 50.0
        svc._raw_drop_window_count = 0.0
        svc._raw_drop_window_last_ns = 0
        svc._raw_consecutive_drops = 1
        svc._raw_dropped_count = 1
        return svc, guard

    def test_a_batch_of_drops_is_counted_in_one_increment(self):
        svc, _ = self.escalating()
        svc.metrics_registry = SimpleNamespace(raw_queue_dropped_total=MagicMock())

        svc._escalate_raw_drop(5)

        svc.metrics_registry.raw_queue_dropped_total.inc.assert_called_once_with(5)

    def test_sustained_drops_halt_even_if_the_guard_refuses(self):
        svc, guard = self.escalating()
        guard.trigger_halt.side_effect = RuntimeError("guard busy")
        svc._raw_consecutive_drops = 100

        svc._escalate_raw_drop()

        guard.trigger_halt.assert_called_once_with("raw_queue_sustained_drops: 100 consecutive")

    def test_degrading_drops_trigger_a_storm_and_mark_a_feature_gap_even_when_both_fail(self):
        svc, guard = self.escalating()
        guard.trigger_storm.side_effect = RuntimeError("guard busy")
        svc.feature_engine = MagicMock()
        svc.feature_engine.mark_gap_all.side_effect = RuntimeError("engine busy")
        svc._raw_consecutive_drops = 10

        svc._escalate_raw_drop()

        guard.trigger_storm.assert_called_once_with("raw_queue_drops: 10 consecutive")
        svc.feature_engine.mark_gap_all.assert_called_once_with()

    def test_a_burst_inside_the_leaky_bucket_window_triggers_a_storm_even_if_the_guard_refuses(self):
        svc, guard = self.escalating()
        guard.trigger_storm.side_effect = RuntimeError("guard busy")

        svc._escalate_raw_drop(60)

        assert guard.trigger_storm.call_args.args[0].startswith("raw_queue_drop_window: 60")


class TestResubscribe:
    async def attempt(self, svc: MarketDataService, reason: str, ok: bool = True) -> None:
        svc._within_reconnect_window = lambda: True
        svc.resubscribe_cooldown_s = 0.0
        svc._last_resubscribe_ts = 0.0
        svc.client.resubscribe = MagicMock(return_value=ok)
        await svc._attempt_resubscribe(7.0, reason=reason)

    @pytest.mark.asyncio
    async def test_a_failed_resubscribe_counts_the_attempt_without_a_registry(self):
        svc = make_service()
        svc.metrics_registry = None

        await self.attempt(svc, "heartbeat_gap", ok=False)

        assert svc._resubscribe_attempts == 1

    @pytest.mark.asyncio
    async def test_a_cached_gap_counter_is_reused(self):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace(feed_reconnect_total=MagicMock())
        child = MagicMock()
        svc._feed_reconnect_gap_metric_child = child

        await self.attempt(svc, "heartbeat_gap")

        child.inc.assert_called_once_with()
        svc.metrics_registry.feed_reconnect_total.labels.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_registry_that_yields_no_gap_counter_does_not_stop_the_resubscribe(self):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace(feed_reconnect_total=MagicMock())
        svc.metrics_registry.feed_reconnect_total.labels.return_value = None

        await self.attempt(svc, "heartbeat_gap", ok=True)

        svc.client.resubscribe.assert_called_once_with()
        assert svc._feed_reconnect_gap_metric_child is None

    @pytest.mark.asyncio
    async def test_a_symbol_gap_resubscribe_has_its_own_counter(self):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace(feed_reconnect_total=MagicMock())

        await self.attempt(svc, "symbol_gap")

        svc.metrics_registry.feed_reconnect_total.labels.assert_called_once_with(result="symbol_gap")

    @pytest.mark.asyncio
    async def test_an_unknown_reason_counts_nothing(self):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace(feed_reconnect_total=MagicMock())

        await self.attempt(svc, "manual")

        svc.metrics_registry.feed_reconnect_total.labels.assert_not_called()
        assert svc._resubscribe_attempts == 0


class TestReconnect:
    @pytest.mark.asyncio
    async def test_inside_the_window_a_reconnect_is_attempted_immediately(self):
        svc = make_service()
        svc._within_reconnect_window = lambda: True
        svc._trigger_reconnect = AsyncMock()
        svc._mark_pending_reconnect = MagicMock()

        await svc._request_reconnect(9.0, reason="heartbeat_gap")

        svc._trigger_reconnect.assert_awaited_once_with(9.0, reason="heartbeat_gap")
        svc._mark_pending_reconnect.assert_not_called()

    @pytest.mark.asyncio
    async def test_outside_the_window_a_reconnect_is_only_marked_pending(self):
        svc = make_service()
        svc._within_reconnect_window = lambda: False
        svc._trigger_reconnect = AsyncMock()
        svc._mark_pending_reconnect = MagicMock()

        await svc._request_reconnect(9.0, reason="heartbeat_gap")

        svc._mark_pending_reconnect.assert_called_once_with(9.0, reason="heartbeat_gap")
        svc._trigger_reconnect.assert_not_awaited()

    async def reconnect(self, svc: MarketDataService, ok: bool = True) -> bool:
        svc._within_reconnect_window = lambda: True
        svc._last_reconnect_ts = 0.0
        svc.reconnect_cooldown_s = 0.0
        return await svc._trigger_reconnect(12.0, reason="heartbeat_gap")

    @pytest.mark.asyncio
    async def test_a_sharded_pipeline_whose_reset_is_applied_reports_connected(self):
        client = SimpleNamespace(reconnect=MagicMock(return_value=True))
        svc = make_service(client)
        svc._md_shards = object.__new__(ShardedMDPipeline)
        svc._md_shards_reconnect_reset = MagicMock(return_value=True)

        assert await self.reconnect(svc) is True

        svc._md_shards_reconnect_reset.assert_called_once_with(drain_inputs=True)
        assert svc.state == FeedState.CONNECTED

    @pytest.mark.asyncio
    async def test_a_single_client_resets_the_book_and_features_globally(self):
        client = SimpleNamespace(reconnect=MagicMock(return_value=True))
        svc = make_service(client)
        svc.lob = MagicMock()
        svc.feature_engine = MagicMock()

        assert await self.reconnect(svc) is True

        svc.lob.reset_books.assert_called_once_with()
        svc.feature_engine.reset_all.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_engines_without_reset_hooks_are_left_untouched_on_reconnect(self):
        client = SimpleNamespace(reconnect=MagicMock(return_value=True))
        svc = make_service(client)
        svc.lob = SimpleNamespace()
        svc.feature_engine = SimpleNamespace()

        assert await self.reconnect(svc) is True
        assert svc.state == FeedState.CONNECTED

    @pytest.mark.asyncio
    async def test_a_missing_book_and_feature_engine_do_not_block_the_reconnect(self):
        client = SimpleNamespace(reconnect=MagicMock(return_value=True))
        svc = make_service(client)
        svc.lob = None
        svc.feature_engine = None

        assert await self.reconnect(svc) is True

    @pytest.mark.asyncio
    async def test_a_queue_drained_concurrently_ends_the_stale_message_purge(self):
        client = SimpleNamespace(reconnect=MagicMock(return_value=True))
        svc = make_service(client)

        class RacyQueue:
            def empty(self) -> bool:
                return False

            def get_nowait(self) -> Any:
                raise asyncio.QueueEmpty

        svc.raw_queue = RacyQueue()

        assert await self.reconnect(svc) is True
        assert svc.state == FeedState.CONNECTED


class TestFeedGapHealth:
    def test_a_symbol_table_mutated_during_the_snapshot_reports_no_gap(self):
        svc = make_service()
        svc._symbol_last_tick = RacingDict({"TXFA6": 1.0})

        assert svc.get_max_feed_gap_s() == 0.0
        assert svc.get_feed_gaps_by_symbol() == {}

    def test_an_active_set_mutated_during_the_snapshot_reports_no_gap(self):
        svc = make_service()
        svc._symbol_last_tick = {"TXFA6": 1.0}
        svc._ever_active_symbols = RacingIterable()

        assert svc.get_active_feed_gap_s() == 0.0

    def test_a_latched_symbol_table_that_races_the_gap_check_reports_no_gap(self):
        svc = make_service()
        svc._symbol_last_tick = RacingDict({"TXFA6": 1.0})

        assert svc.get_active_feed_gap_s() == 0.0

    def active_service(self, now: float, **client: Any) -> MarketDataService:
        svc = make_service(SimpleNamespace(**client))
        svc._ever_active_symbols = {"TXFA6", "TMFA6", "TXOA6C20000", "2330", "MXFA6"}
        svc._symbol_last_tick = {
            "TXFA6": now - 4.0,
            "TMFA6": now - 9.0,
            "TXOA6C20000": now - 500.0,
            "2330": now - 700.0,
        }
        return svc

    def test_latched_symbols_without_a_tick_options_and_equities_never_set_the_gap(self):
        now = time.monotonic()
        svc = self.active_service(now, subscribed_codes=None)
        svc.metrics_registry = None

        gap = svc.get_active_feed_gap_s()

        assert 8.5 < gap < 12.0

    def test_an_unreadable_alias_map_keeps_every_latched_symbol_in_the_health_signal(self):
        now = time.monotonic()
        svc = self.active_service(
            now,
            subscribed_codes=frozenset({"TXFA6"}),
            alias_to_actual=RacingDict({"TXFR1": "TXFA6"}),
        )

        gap = svc.get_active_feed_gap_s()

        assert 8.5 < gap < 12.0

    def test_an_alias_is_only_credited_when_its_config_code_was_subscribed(self):
        now = time.monotonic()
        svc = self.active_service(
            now,
            subscribed_codes=frozenset({"TXFR1"}),
            alias_to_actual={"TXFR1": "TXFA6", "TMFR1": "TMFA6", 5: "bad", "TXFR2": ""},
        )

        gap = svc.get_active_feed_gap_s()

        assert 3.5 < gap < 6.0
        assert "TMFA6" not in svc._ever_active_symbols

    def test_an_unsubscribed_latched_symbol_is_unlatched_without_a_metric_and_survives_a_broken_one(self):
        now = time.monotonic()
        svc = self.active_service(now, subscribed_codes=frozenset({"TXFA6"}))
        svc.metrics_registry = None

        assert 3.5 < svc.get_active_feed_gap_s() < 6.0
        assert "TMFA6" not in svc._ever_active_symbols

        svc._ever_active_symbols.add("TMFA6")
        counter = MagicMock()
        counter.labels.side_effect = RuntimeError("label failed")
        svc.metrics_registry = SimpleNamespace(
            feed_gap_latched_silent_symbols_total=counter, cap_symbol=lambda symbol: symbol
        )

        assert 3.5 < svc.get_active_feed_gap_s() < 6.0
        counter.labels.assert_called_once_with(symbol="TMFA6", action="unsubscribed")

    def test_a_client_without_a_subscription_set_leaves_membership_unknown(self):
        now = time.monotonic()
        svc = self.active_service(now)
        svc.client = None
        svc.metrics_registry = None

        assert 8.5 < svc.get_active_feed_gap_s() < 12.0


class TestSessionWindows:
    def fake_calendar(self, **overrides: Any) -> SimpleNamespace:
        fields: dict[str, Any] = {
            "_tz": TAIPEI,
            "is_trading_hours": lambda now, product_type: True,
            "is_trading_day": lambda day: True,
            "get_session_open": lambda day: dt.datetime(day.year, day.month, day.day, 8, 45, tzinfo=TAIPEI),
        }
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def use_calendar(self, monkeypatch, calendar: Any) -> None:
        module = types.ModuleType("hft_platform.core.market_calendar")
        module.get_calendar = lambda: calendar
        monkeypatch.setitem(sys.modules, "hft_platform.core.market_calendar", module)

    def test_the_calendar_decides_whether_it_is_trading_hours_and_the_gauge_follows(self, monkeypatch):
        gauge = MagicMock()
        svc = make_service()
        svc.metrics_registry = SimpleNamespace(market_trading_hours_active=gauge)
        self.use_calendar(monkeypatch, self.fake_calendar(is_trading_hours=lambda now, product_type: False))

        assert svc._is_trading_hours() is False
        gauge.set.assert_called_once_with(0)

    @pytest.mark.parametrize(
        ("fixed", "expected"),
        [
            (dt.datetime(2026, 12, 19, 10, 0, tzinfo=TAIPEI), False),
            (dt.datetime(2026, 12, 21, 10, 0, tzinfo=TAIPEI), True),
            (dt.datetime(2026, 12, 21, 8, 44, tzinfo=TAIPEI), False),
            (dt.datetime(2026, 12, 21, 13, 46, tzinfo=TAIPEI), False),
        ],
    )
    def test_without_a_calendar_the_futures_day_session_is_the_fallback(self, monkeypatch, fixed, expected):
        svc = make_service()
        svc.metrics_registry = None
        module = types.ModuleType("hft_platform.core.market_calendar")

        def broken() -> None:
            raise RuntimeError("calendar unavailable")

        module.get_calendar = broken
        monkeypatch.setitem(sys.modules, "hft_platform.core.market_calendar", module)
        monkeypatch.setattr(md, "dt", frozen_dt(fixed))

        assert svc._is_trading_hours() is expected

    def grace(self, monkeypatch, calendar: Any, now: dt.datetime, grace_s: float = 300.0) -> tuple[bool, MagicMock]:
        svc = make_service()
        gauge = MagicMock()
        svc.metrics_registry = SimpleNamespace(market_open_grace_active=gauge)
        svc._market_open_grace_s = grace_s
        self.use_calendar(monkeypatch, calendar)
        monkeypatch.setattr(md, "dt", frozen_dt(now))
        return svc._is_market_open_grace_period(), gauge

    def test_a_disabled_grace_period_never_applies(self):
        svc = make_service()
        svc._market_open_grace_s = 0.0

        assert svc._is_market_open_grace_period() is False

    def test_a_missing_calendar_module_means_no_grace(self, monkeypatch):
        svc = make_service()
        svc._market_open_grace_s = 300.0
        monkeypatch.setitem(sys.modules, "hft_platform.core.market_calendar", types.ModuleType("empty"))

        assert svc._is_market_open_grace_period() is False

    def test_shortly_after_the_open_the_grace_gauge_is_raised(self, monkeypatch):
        now = dt.datetime(2026, 12, 21, 8, 47, tzinfo=TAIPEI)

        result, gauge = self.grace(monkeypatch, self.fake_calendar(), now)

        assert result is True
        gauge.set.assert_called_once_with(1)

    def test_well_after_the_open_the_grace_gauge_is_lowered(self, monkeypatch):
        now = dt.datetime(2026, 12, 21, 9, 30, tzinfo=TAIPEI)

        result, gauge = self.grace(monkeypatch, self.fake_calendar(), now)

        assert result is False
        gauge.set.assert_called_once_with(0)

    def test_before_the_open_there_is_no_grace(self, monkeypatch):
        now = dt.datetime(2026, 12, 21, 8, 0, tzinfo=TAIPEI)

        result, _ = self.grace(monkeypatch, self.fake_calendar(), now)

        assert result is False

    def test_a_non_trading_day_has_no_grace(self, monkeypatch):
        now = dt.datetime(2026, 12, 19, 8, 47, tzinfo=TAIPEI)

        result, gauge = self.grace(monkeypatch, self.fake_calendar(is_trading_day=lambda day: False), now)

        assert result is False
        gauge.set.assert_not_called()

    def test_a_day_without_a_session_open_has_no_grace(self, monkeypatch):
        now = dt.datetime(2026, 12, 21, 8, 47, tzinfo=TAIPEI)

        result, _ = self.grace(monkeypatch, self.fake_calendar(get_session_open=lambda day: None), now)

        assert result is False

    def test_a_calendar_that_raises_means_no_grace(self, monkeypatch):
        now = dt.datetime(2026, 12, 21, 8, 47, tzinfo=TAIPEI)

        def broken(day: Any) -> None:
            raise RuntimeError("calendar broken")

        result, _ = self.grace(monkeypatch, self.fake_calendar(is_trading_day=broken), now)

        assert result is False

    def test_a_registry_without_the_grace_gauge_still_answers(self, monkeypatch):
        svc = make_service()
        svc.metrics_registry = SimpleNamespace()
        svc._market_open_grace_s = 300.0
        self.use_calendar(monkeypatch, self.fake_calendar())
        monkeypatch.setattr(md, "dt", frozen_dt(dt.datetime(2026, 12, 21, 8, 47, tzinfo=TAIPEI)))

        assert svc._is_market_open_grace_period() is True
