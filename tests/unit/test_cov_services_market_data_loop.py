"""MarketDataService core loop: raw intake, normalisation failures, redis publishing and callback parsing."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.events import BidAskEvent, TickEvent
from hft_platform.services import market_data as md
from hft_platform.services._md_sharded import ShardedMDPipeline
from hft_platform.services.market_data import MarketDataService


def make_service(extra_env: dict | None = None, **kwargs: Any):
    tmp = tempfile.TemporaryDirectory()
    cfg = Path(tmp.name) / "symbols.yaml"
    cfg.write_text("symbols:\n  - code: '2330'\n    exchange: 'TSE'\n    price_scale: 10000\n")
    env = {
        "HFT_FEATURE_ENGINE_ENABLED": "0",
        "SYMBOLS_CONFIG": str(cfg),
        "HFT_MONITOR_LIVE_ENABLED": "0",
    }
    env.update(extra_env or {})
    bus = MagicMock(spec=RingBufferBus)
    client = MagicMock()
    with patch.dict(os.environ, env):
        svc = MarketDataService(bus, asyncio.Queue(maxsize=100), client, **kwargs)
    svc._tmp = tmp
    return svc


def tick(symbol: str = "2330") -> TickEvent:
    return TickEvent(meta=None, symbol=symbol, price=5_000_000, volume=1)


def events_named(logs: list[dict], name: str) -> list[dict]:
    return [e for e in logs if e["event"] == name]


class TestSymbolGapOverrides:
    def test_well_formed_pairs_survive_a_malformed_neighbour(self):
        parsed = md._parse_symbol_gap_overrides("TXFA6=5, ,BAD,TMFA6=-1,MXFA6=x,TXFB6=2.5")

        assert parsed == {"TXFA6": 5.0, "TXFB6": 2.5}

    def test_a_blank_string_yields_no_overrides(self):
        assert md._parse_symbol_gap_overrides("") == {}


class TestFastCallbackExtraction:
    def test_a_keyword_payload_that_is_not_market_data_is_ignored(self):
        assert md._try_fast_extract_callback_payload(quote={"unrelated": 1}) == (None, None)

    def test_a_two_argument_callback_with_an_anonymous_first_argument_has_no_exchange(self):
        assert md._try_fast_extract_callback_payload(5, {"code": "TXF"}) == (None, {"code": "TXF"})

    def test_a_swapped_two_argument_callback_takes_a_string_second_argument_as_the_exchange(self):
        assert md._try_fast_extract_callback_payload({"code": "TXF"}, "TAIFEX") == ("TAIFEX", {"code": "TXF"})

    def test_a_swapped_two_argument_callback_with_an_anonymous_second_argument_has_no_exchange(self):
        assert md._try_fast_extract_callback_payload({"code": "TXF"}, 7) == (None, {"code": "TXF"})

    def test_a_two_argument_callback_with_no_market_data_yields_nothing(self):
        assert md._try_fast_extract_callback_payload("a", "b") == (None, None)

    def test_a_three_argument_callback_finds_the_last_market_data_payload(self):
        quote = {"code": "TXF"}

        assert md._try_fast_extract_callback_payload("TAIFEX", "x", quote) == ("TAIFEX", quote)

    def test_a_three_argument_callback_keeps_an_explicit_exchange(self):
        quote = {"code": "TXF"}

        assert md._try_fast_extract_callback_payload("TAIFEX", "x", quote, exchange="OVERRIDE") == ("OVERRIDE", quote)

    def test_a_three_argument_callback_without_market_data_yields_nothing(self):
        assert md._try_fast_extract_callback_payload(1, 2, 3) == (None, None)


class TestConstructionFaultTolerance:
    def test_a_tick_dispatcher_that_refuses_the_gap_hook_does_not_stop_construction(self):
        engine = MagicMock()
        engine.feature_set_id.return_value = "fs"
        client = MagicMock()
        client._tick_dispatcher.set_on_drop_callback.side_effect = RuntimeError("dispatcher busy")

        with patch.dict(os.environ, {"HFT_MONITOR_LIVE_ENABLED": "0"}):
            svc = MarketDataService(MagicMock(spec=RingBufferBus), asyncio.Queue(), client, feature_engine=engine)

        assert svc.feature_engine is engine
        client._tick_dispatcher.set_on_drop_callback.assert_called_once_with(engine.mark_gap_all)

    def test_a_book_engine_without_metadata_support_is_tolerated(self, monkeypatch):
        class BareBook:
            pass

        monkeypatch.setattr(md, "LOBEngine", BareBook)

        with patch.dict(os.environ, {"HFT_FEATURE_ENGINE_ENABLED": "0", "HFT_MONITOR_LIVE_ENABLED": "0"}):
            svc = MarketDataService(MagicMock(spec=RingBufferBus), asyncio.Queue(), MagicMock())

        assert isinstance(svc.lob, BareBook)
        assert svc.normalizer is not None


class TestPublishToRedis:
    def test_a_bid_ask_snapshot_reuses_one_payload_per_symbol_and_zero_fills_missing_levels(self):
        svc = make_service()
        publisher = MagicMock()
        svc._redis_publisher = publisher
        first = SimpleNamespace(
            symbol="2330",
            meta=SimpleNamespace(local_ts=111),
            bids=[(100, 1), (99, 2)],
            asks=[(101, 3)],
        )
        second = SimpleNamespace(symbol="2330", meta=None, local_ts=222, bids=[(100, 1)], asks=[], price=5, volume=None)

        svc._publish_to_redis(first, None)
        svc._publish_to_redis(second, None)

        payload = publisher.publish_market_data.call_args_list[0].args[0]
        assert publisher.publish_market_data.call_args_list[1].args[0] is payload
        assert payload["ingest_ts"] == 222
        assert payload["bids_price"] == [100, 0, 0, 0, 0]
        assert payload["asks_price"] == [101, 0, 0, 0, 0]
        assert (payload["price_scaled"], payload["volume"]) == (5, 0)

    def test_an_event_without_any_timestamp_is_stamped_with_the_wall_clock(self):
        svc = make_service()
        publisher = MagicMock()
        svc._redis_publisher = publisher

        svc._publish_to_redis(SimpleNamespace(symbol="2330", meta=None), None)

        assert publisher.publish_market_data.call_args.args[0]["ingest_ts"] > 0

    def test_publisher_failures_are_counted_and_warned_only_on_the_first_of_each_thousand(self):
        svc = make_service()
        publisher = MagicMock()
        publisher.publish_market_data.side_effect = ConnectionError("redis down")
        svc._redis_publisher = publisher

        with capture_logs() as logs:
            svc._publish_to_redis(SimpleNamespace(symbol="2330"), None)
            svc._publish_to_redis(SimpleNamespace(symbol="2330"), None)

        assert svc._redis_pub_error_count == 2
        assert len(events_named(logs, "redis_publish_error")) == 1

    def test_without_a_publisher_nothing_is_published(self):
        svc = make_service()
        svc._redis_publisher = None

        svc._publish_to_redis(SimpleNamespace(symbol="2330"), None)

        assert svc._redis_payload_cache == {}


async def drive(svc: MarketDataService, messages: list, process=None) -> list:
    svc._connect_sequence = AsyncMock()
    svc._monitor_loop = AsyncMock()
    svc._watchdog_loop = AsyncMock()
    seen: list = []

    def process_raw(raw: Any) -> None:
        seen.append(raw)
        if len(seen) >= len(messages):
            svc.running = False

    svc._process_raw = process or process_raw
    for message in messages:
        svc.raw_queue.put_nowait(message)
    await svc.run()
    return seen


class TestRunLoop:
    @pytest.mark.asyncio
    async def test_a_sharded_pipeline_takes_over_the_whole_run(self):
        svc = make_service()
        svc._md_shards = object.__new__(ShardedMDPipeline)
        svc._run_sharded = AsyncMock()
        svc._connect_sequence = AsyncMock()

        await svc.run()

        svc._run_sharded.assert_awaited_once()
        svc._connect_sequence.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tuple_messages_are_unwrapped_and_the_tap_sequence_is_published(self, monkeypatch):
        svc = make_service()
        taps: list[int] = []
        monkeypatch.setattr(md, "set_pending_tap_seq", taps.append)

        seen = await drive(svc, [("TAIFEX", {"code": "A"}), ("TAIFEX", {"code": "B"}, 7), {"code": "C"}])

        assert seen == [{"code": "A"}, {"code": "B"}, {"code": "C"}]
        assert taps == [0, 7, 0]
        assert svc.metrics["count"] == 3

    @pytest.mark.asyncio
    async def test_the_high_watermark_warns_once_and_re_arms_after_the_queue_drains(self):
        svc = make_service()
        svc._raw_queue_size = 4
        svc._raw_queue_high_watermark = 0.5

        with capture_logs() as logs:
            await drive(svc, [{"code": str(i)} for i in range(5)])

        assert len(events_named(logs, "raw_queue high watermark")) == 1
        assert svc._high_watermark_warned is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message", "sample"),
        [
            ({"code": "TXF", "close": 5, "ignored": 1}, "{'code': 'TXF', 'close': 5}"),
            (SimpleNamespace(code="TMF"), "TMF"),
            (SimpleNamespace(), "SimpleNamespace"),
        ],
    )
    async def test_raw_logging_samples_the_payload_without_dumping_it(self, message, sample):
        svc = make_service()
        svc.log_raw = True
        svc.log_raw_every = 1

        with capture_logs() as logs:
            await drive(svc, [message])

        (entry,) = events_named(logs, "MD Raw Recv")
        assert entry["sample"] == sample

    @pytest.mark.asyncio
    async def test_an_unbounded_raw_queue_never_raises_the_watermark(self):
        svc = make_service()
        svc._raw_queue_size = 0

        with capture_logs() as logs:
            await drive(svc, [{"code": "A"}, {"code": "B"}])

        assert events_named(logs, "raw_queue high watermark") == []

    @pytest.mark.asyncio
    async def test_raw_logging_is_sampled_not_per_message(self):
        svc = make_service()
        svc.log_raw = True
        svc.log_raw_every = 2

        with capture_logs() as logs:
            await drive(svc, [{"code": "A"}, {"code": "B"}, {"code": "C"}])

        assert len(events_named(logs, "MD Raw Recv")) == 1

    @pytest.mark.asyncio
    async def test_a_fault_in_message_processing_is_logged_and_the_book_worker_is_stopped(self):
        svc = make_service()
        svc.lob = MagicMock()

        def boom(raw: Any) -> None:
            raise RuntimeError("processing exploded")

        with capture_logs() as logs:
            await drive(svc, [{"code": "A"}], process=boom)

        assert [e["error"] for e in events_named(logs, "MD Error")] == ["processing exploded"]
        svc.lob.stop.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_a_book_engine_without_a_stop_hook_is_left_alone_on_shutdown(self):
        svc = make_service()
        svc.lob = SimpleNamespace(start_metrics_worker=lambda loop: None)

        seen = await drive(svc, [{"code": "A"}])

        assert seen == [{"code": "A"}]


class StubNormalizer:
    def __init__(self, tick_result: Any = None, bidask_result: Any = None, fail: bool = False) -> None:
        self.tick_result = tick_result
        self.bidask_result = bidask_result
        self.fail = fail

    def normalize_tick(self, raw: Any) -> Any:
        if self.fail:
            raise ValueError("bad tick")
        return self.tick_result

    def normalize_bidask(self, raw: Any) -> Any:
        if self.fail:
            raise ValueError("bad bidask")
        return self.bidask_result


def wired(svc: MarketDataService, **overrides: Any) -> MarketDataService:
    svc.lob = SimpleNamespace(process_event=lambda event: SimpleNamespace(mid=1))
    svc._maybe_update_features = lambda event, stats: None
    svc._publish_events = MagicMock()
    svc._emit_trace = MagicMock()
    svc._record_direct = False
    for name, value in overrides.items():
        setattr(svc, name, value)
    return svc


class TestProcessRaw:
    def test_a_payload_that_is_neither_tick_nor_bid_ask_is_discarded(self):
        svc = wired(make_service())

        svc._process_raw({"unrelated": 1})

        svc._publish_events.assert_not_called()

    def test_tick_and_bid_ask_events_are_published_even_without_feed_counters(self):
        svc = wired(make_service(), _feed_events_tick_child=None, _feed_events_bidask_child=None)
        bidask = BidAskEvent(meta=None, symbol="2330", bids=[(100, 1)], asks=[(101, 1)])
        svc.normalizer = StubNormalizer(tick_result=tick(), bidask_result=bidask)

        svc._process_raw({"close": 1})
        svc._process_raw({"bid_price": [1]})

        assert [c.args[0] for c in svc._publish_events.call_args_list] == [svc.normalizer.tick_result, bidask]

    def test_a_failing_storm_guard_cannot_break_normalisation_recovery_or_escalation(self):
        guard = MagicMock()
        guard.report_norm_recovery.side_effect = RuntimeError("guard busy")
        guard.report_norm_failure.side_effect = RuntimeError("guard busy")
        svc = wired(make_service(), _storm_guard=guard)
        svc._norm_consecutive_failures = svc._NORM_FAILURE_ESCALATE
        svc.normalizer = StubNormalizer(fail=True)

        svc._process_raw({"close": 1})
        svc.normalizer = StubNormalizer(tick_result=tick())
        svc._process_raw({"close": 1})

        guard.report_norm_failure.assert_called_once_with(svc._NORM_FAILURE_ESCALATE + 1)
        guard.report_norm_recovery.assert_called_once_with()
        assert svc._norm_consecutive_failures == 0
        svc._publish_events.assert_called_once()

    def test_normalised_events_are_logged_at_the_configured_sampling_rate(self):
        svc = wired(make_service(), log_normalized=True, log_normalized_every=2)
        svc.normalizer = StubNormalizer(tick_result=tick("TXFA6"))

        with capture_logs() as logs:
            for _ in range(4):
                svc._process_raw({"close": 1})

        assert [e["symbol"] for e in events_named(logs, "MD Normalized")] == ["TXFA6", "TXFA6"]

    @pytest.mark.parametrize("registry_has_metric", [True, False])
    def test_a_failing_book_latency_metric_never_blocks_publication(self, registry_has_metric):
        observer = MagicMock()
        observer.observe.side_effect = RuntimeError("metric broke")
        registry = SimpleNamespace(
            lob_only_latency_ns=observer if registry_has_metric else None,
            process_raw_error_total=MagicMock(),
        )
        if not registry_has_metric:
            del registry.lob_only_latency_ns
        svc = wired(
            make_service(),
            metrics_registry=registry,
            _md_latency_sample_every=1,
            _lob_only_latency_metric_child=None,
            _feed_events_tick_child=None,
        )
        svc.normalizer = StubNormalizer(tick_result=tick())

        svc._process_raw({"close": 1})

        svc._publish_events.assert_called_once()
        assert observer.observe.call_count == (1 if registry_has_metric else 0)

    def test_events_are_not_traced_when_no_trace_sampler_is_configured(self):
        svc = wired(make_service(), _trace_sampler=None)
        svc.normalizer = StubNormalizer(tick_result=tick())

        svc._process_raw({"close": 1})

        svc._emit_trace.assert_not_called()
        svc._publish_events.assert_called_once()

    def test_a_feature_update_is_traced_with_its_quality_flags(self):
        update = SimpleNamespace(symbol="2330", feature_set_id="fs-1", quality_flags=3, changed_mask=5)
        svc = wired(make_service(), _trace_sampler=object())
        svc._maybe_update_features = lambda event, stats: update
        svc.normalizer = StubNormalizer(tick_result=tick())

        svc._process_raw({"close": 1})

        traced = {c.args[0]: c.args[2] for c in svc._emit_trace.call_args_list}
        assert traced["md_event"]["has_feature_update"] is True
        assert traced["feature_update"] == {
            "symbol": "2330",
            "feature_set_id": "fs-1",
            "quality_flags": 3,
            "changed_mask": 5,
        }
