"""Sharded market-data pipeline: environment parsing, worker failure paths, committed view and service glue."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from hft_platform.events import BidAskEvent, LOBStatsEvent, MetaData, TickEvent
from hft_platform.services import _md_sharded as sharded
from hft_platform.services._md_sharded import (
    CommittedMDView,
    MarketDataShardingMixin,
    MDWorkerCrashedError,
    ShardedMDPipeline,
    ShardWorker,
)


def raw_of(sym: str, n: int = 0) -> dict:
    return {"code": sym, "n": n}


def result_of(raw: dict, w: ShardWorker) -> tuple:
    return (raw["code"], raw, None, None, None, None, None, w.epoch)


def make_pipe(**kwargs: Any) -> ShardedMDPipeline:
    kwargs.setdefault("compute", result_of)
    kwargs.setdefault("commit", lambda result: None)
    return ShardedMDPipeline(kwargs.pop("n_workers", 1), kwargs.pop("capacity", 8), kwargs.pop("budget", 8), **kwargs)


def closed_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    loop.close()
    return loop


def tick(symbol: str = "TXFA6", direction: int = 0) -> TickEvent:
    return TickEvent(
        meta=MetaData(seq=1, source_ts=10, local_ts=20, topic="tick"),
        symbol=symbol,
        price=1_000_000,
        volume=2,
        trade_direction=direction,
        trade_confidence=800,
    )


def bidask(symbol: str = "TXFA6") -> BidAskEvent:
    return BidAskEvent(meta=MetaData(seq=2, source_ts=10, local_ts=20, topic="bidask"), symbol=symbol, bids=[], asks=[])


def lob_stats() -> LOBStatsEvent:
    return LOBStatsEvent(symbol="TXFA6", ts=1, imbalance=0.0, best_bid=100, best_ask=101, bid_depth=5, ask_depth=5)


class Recorder:
    """Records every call made on it, by method name."""

    def __init__(self, **returns: Any) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._returns = returns

    def __getattr__(self, name: str):
        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args, kwargs))
            outcome = self._returns.get(name)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return call

    def names(self) -> list[str]:
        return [name for name, _, _ in self.calls]


class Host(MarketDataShardingMixin):
    _NORM_FAILURE_ESCALATE = 3
    _FEATURE_FAILURE_ESCALATE = 3

    def __init__(self, **attrs: Any) -> None:
        self.feature_engine = None
        self._storm_guard = None
        self.metrics_registry = None
        self._feature_set_id_cached = "fs"
        self._feature_shadow_engine = None
        self.client = SimpleNamespace()
        self._raw_queue_size = 100
        self.lob = None
        self.normalizer = None
        self._md_sg_proxy = None
        self._md_fe_process = None
        self._md_feature_error_child = None
        self._md_crash_future = None
        self._md_drops_seen = 0
        self.__dict__.update(attrs)


class TestEnvironmentParsing:
    def test_a_non_numeric_worker_count_keeps_the_single_loop_path(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_WORKERS", "many")

        with capture_logs() as logs:
            assert sharded.md_workers_from_env() == 0

        assert [(e["event"], e["value"]) for e in logs] == [("md_workers_env_invalid", "many")]

    def test_a_negative_worker_count_is_clamped_to_zero(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_WORKERS", "-3")

        assert sharded.md_workers_from_env() == 0

    def test_a_worker_count_is_read_verbatim(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_WORKERS", "4")

        assert sharded.md_workers_from_env() == 4

    def test_a_non_numeric_commit_budget_falls_back_to_the_default(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_COMMIT_BUDGET", "lots")

        assert sharded.md_commit_budget_from_env() == 256

    def test_a_zero_commit_budget_is_raised_to_one(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_COMMIT_BUDGET", "0")

        assert sharded.md_commit_budget_from_env() == 1


class TestDefaultSymbolOf:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ({"code": "TXFA6"}, "TXFA6"),
            ({"symbol": "MXFA6"}, "MXFA6"),
            ({"code": "", "symbol": "TMFA6"}, "TMFA6"),
            ({"code": 2330}, ""),
            ({}, ""),
            (SimpleNamespace(code="2330"), "2330"),
            (SimpleNamespace(symbol="2317"), "2317"),
            (SimpleNamespace(code=None, symbol="2454"), "2454"),
            (SimpleNamespace(code=7), ""),
            (object(), ""),
        ],
    )
    def test_the_symbol_is_taken_from_dicts_and_objects_alike(self, raw, expected):
        assert sharded.default_symbol_of(raw) == expected


class TestPipelineLifecycle:
    def test_a_pipeline_needs_at_least_one_worker(self):
        with pytest.raises(ValueError, match="n_workers"):
            ShardedMDPipeline(0, 8, 8, result_of, lambda result: None)

    def test_a_worker_that_will_not_join_is_reported_and_stop_returns_false(self):
        pipe = make_pipe()
        joined: list[float] = []
        pipe._workers[0].thread = SimpleNamespace(is_alive=lambda: True, join=joined.append)

        with capture_logs() as logs:
            assert pipe.stop(join_timeout_s=0.01) is False

        assert joined == [0.01]
        assert [(e["event"], e["worker"]) for e in logs] == [("md_worker_join_timeout", 0)]
        assert pipe.admitting is False

    def test_stop_without_threads_reports_a_clean_join(self):
        pipe = make_pipe(n_workers=2)

        assert pipe.stop() is True
        assert all(w.stopping for w in pipe._workers)

    def test_a_dead_pipeline_is_not_healthy_and_refuses_a_reset(self):
        pipe = make_pipe()

        assert pipe.healthy() is False
        assert pipe.request_reset({"TXFA6"}) is False
        assert not pipe._workers[0].inbox


class TestWorkerLoop:
    def test_a_rejected_input_is_counted_and_the_worker_keeps_serving(self):
        pipe = make_pipe()
        w = pipe._workers[0]

        def compute(raw: dict, worker: ShardWorker):
            if raw["n"] == 0:
                return None
            worker.stopping = True
            return result_of(raw, worker)

        pipe._compute = compute
        w.inbox.extend([raw_of("A", 0), raw_of("A", 1)])

        pipe._run_worker(w)

        assert w.rejected == 1
        assert [r[0] for r in w.outbox] == ["A"]
        assert w.seen == {"A"}

    def test_without_a_loop_the_wake_up_is_a_noop(self):
        pipe = make_pipe()
        pipe._loop = None
        pipe._wake_pending = True

        pipe._schedule_drain_threadsafe()

        assert pipe._wake_pending is True

    def test_a_closed_loop_clears_the_pending_wake_up(self):
        pipe = make_pipe()
        pipe._loop = closed_loop()
        pipe._wake_pending = True

        pipe._schedule_drain_threadsafe()

        assert pipe._wake_pending is False

    def test_the_first_crash_is_kept_and_an_unreachable_loop_is_logged(self):
        reported: list[tuple[int, BaseException]] = []
        pipe = make_pipe(on_crash=lambda idx, exc: reported.append((idx, exc)))
        pipe._loop = closed_loop()
        first = ValueError("first")
        second = KeyError("second")

        with capture_logs() as logs:
            pipe._worker_crashed(pipe._workers[0], first)
            pipe._worker_crashed(pipe._workers[0], second)

        assert pipe.crashed is first
        assert pipe.admitting is False
        assert reported == []
        assert [e["event"] for e in logs if e["event"] == "md_worker_crash_unreported_loop_closed"] == [
            "md_worker_crash_unreported_loop_closed"
        ] * 2

    def test_a_crash_without_a_supervisor_callback_only_stops_admission(self):
        pipe = make_pipe()
        pipe._loop = closed_loop()
        pipe._admitting = True

        pipe._worker_crashed(pipe._workers[0], RuntimeError("dead"))

        assert isinstance(pipe.crashed, RuntimeError)
        assert pipe.admitting is False


class TestDrain:
    def test_a_failing_commit_is_counted_and_later_results_still_commit(self):
        committed: list[str] = []

        def commit(result: tuple) -> None:
            if result[0] == "BAD":
                raise ValueError("commit boom")
            committed.append(result[0])

        pipe = make_pipe(commit=commit)
        w = pipe._workers[0]
        w.outbox.extend(result_of(raw_of(sym), w) for sym in ("A", "BAD", "B"))

        with capture_logs() as logs:
            pipe.drain()

        assert committed == ["A", "B"]
        assert pipe.committed == 2
        assert pipe.commit_errors == 1
        assert [(e["event"], e["error"]) for e in logs] == [("md_commit_failed", "commit boom")]

    def test_a_reset_marker_without_a_listener_is_consumed_silently(self):
        pipe = make_pipe()
        w = pipe._workers[0]
        w.outbox.append((sharded._RESET_MARKER, frozenset({"A"}), None, None, None, None, None, 1))

        pipe.drain()

        assert pipe.committed == 0
        assert pipe.commit_errors == 0
        assert not w.outbox

    def test_a_reset_marker_reaches_its_listener_with_the_symbols(self):
        seen: list[frozenset] = []
        pipe = make_pipe(on_reset_committed=seen.append)
        w = pipe._workers[0]
        w.outbox.append((sharded._RESET_MARKER, frozenset({"A", "B"}), None, None, None, None, None, 1))

        pipe.drain()

        assert seen == [frozenset({"A", "B"})]

    def test_leftovers_are_rescheduled_on_the_loop(self):
        scheduled: list[Any] = []
        pipe = make_pipe(budget=1)
        pipe._loop = SimpleNamespace(call_soon=scheduled.append)
        w = pipe._workers[0]
        w.outbox.extend(result_of(raw_of(sym), w) for sym in ("A", "B"))

        pipe.drain()

        assert pipe.committed == 1
        assert scheduled == [pipe.drain]

    def test_leftovers_are_not_rescheduled_twice_when_a_wake_up_is_already_pending(self):
        scheduled: list[Any] = []
        pipe = make_pipe(budget=1)
        pipe._loop = SimpleNamespace(call_soon=scheduled.append)
        pipe._on_drain = lambda: setattr(pipe, "_wake_pending", True)
        w = pipe._workers[0]
        w.outbox.extend(result_of(raw_of(sym), w) for sym in ("A", "B"))

        pipe.drain()

        assert pipe.committed == 1
        assert scheduled == []
        assert len(w.outbox) == 1

    def test_leftovers_without_a_loop_stay_queued(self):
        pipe = make_pipe(budget=1)
        pipe._loop = None
        w = pipe._workers[0]
        w.outbox.extend(result_of(raw_of(sym), w) for sym in ("A", "B"))

        pipe.drain()

        assert pipe.committed == 1
        assert len(w.outbox) == 1


def snapshot(symbol: str, l1: Any = None, features: Any = None, meta: Any = None) -> tuple:
    return (symbol, None, None, None, l1, features, meta, 0)


class FeatureSet:
    feature_set_id = "lob_v3"
    schema_version = 4


class FeatureEngineStub:
    _index_by_id = {"alpha": 0, "beta": 1}
    _feature_set = FeatureSet()
    _feature_ids = ("alpha", "beta")

    def active_profile_id(self) -> str:
        return "profile-a"


class TestCommittedView:
    def test_clear_without_symbols_forgets_everything(self):
        view = CommittedMDView()
        view.publish("A", snapshot("A"))
        view.publish("B", snapshot("B"))

        view.clear()

        assert view.snapshot("A") is None
        assert view.snapshot("B") is None
        assert view.seq("A") == 0

    def test_clear_with_symbols_forgets_only_those(self):
        view = CommittedMDView()
        view.publish("A", snapshot("A"))
        view.publish("B", snapshot("B"))

        view.clear({"A", "never-seen"})

        assert view.snapshot("A") is None
        assert view.snapshot("B") is not None
        assert view.seq("B") == 2

    def test_the_commit_sequence_numbers_every_publish(self):
        view = CommittedMDView()

        view.publish("A", snapshot("A"))
        view.publish("A", snapshot("A"))

        assert view.seq("A") == 2
        assert view.seq("missing") == 0

    def test_mid_price_is_zero_without_a_committed_book(self):
        view = CommittedMDView()
        view.publish("NOBOOK", snapshot("NOBOOK", l1=None))
        view.publish("BOOK", snapshot("BOOK", l1=(5, 100, 102, 202, 2, 0, 0)))

        assert view.get_mid_price_x2("absent") == 0
        assert view.get_mid_price_x2("NOBOOK") == 0
        assert view.get_mid_price_x2("BOOK") == 202

    def test_a_feature_is_looked_up_by_id_in_the_committed_tuple(self):
        view = CommittedMDView(FeatureEngineStub())
        view.publish("A", snapshot("A", features=(1.5, 7)))
        view.publish("SHORT", snapshot("SHORT", features=(1.5,)))
        view.publish("EMPTY", snapshot("EMPTY", features=None))

        assert view.get_feature("A", "beta") == 7
        assert view.get_feature("absent", "alpha") is None
        assert view.get_feature("A", "unknown") is None
        assert view.get_feature("SHORT", "beta") is None
        assert view.get_feature("EMPTY", "alpha") is None

    def test_the_feature_view_mirrors_the_engine_view_of_the_committed_state(self):
        view = CommittedMDView(FeatureEngineStub())
        view.publish("A", snapshot("A", features=(1.5, 7), meta=(9, 100, 200, 3, 555)))

        assert view.get_feature_view("A") == {
            "symbol": "A",
            "feature_set_id": "lob_v3",
            "feature_profile_id": "profile-a",
            "schema_version": 4,
            "seq": 9,
            "source_ts_ns": 100,
            "local_ts_ns": 200,
            "quality_flags": 3,
            "feature_ids": ("alpha", "beta"),
            "values": (1.5, 7),
        }

    def test_no_feature_view_without_an_engine_a_snapshot_or_feature_meta(self):
        with_engine = CommittedMDView(FeatureEngineStub())
        with_engine.publish("NOMETA", snapshot("NOMETA", meta=None))
        without_engine = CommittedMDView(None)
        without_engine.publish("A", snapshot("A", meta=(1, 2, 3, 4, 5)))

        assert with_engine.get_feature_view("absent") is None
        assert with_engine.get_feature_view("NOMETA") is None
        assert without_engine.get_feature_view("A") is None

    def test_last_update_is_taken_from_the_feature_meta(self):
        view = CommittedMDView(FeatureEngineStub())
        view.publish("A", snapshot("A", meta=(9, 100, 200, 3, 555)))
        view.publish("NOMETA", snapshot("NOMETA", meta=None))

        assert view.last_update_ns("A") == 555
        assert view.last_update_ns("NOMETA") is None
        assert view.last_update_ns("absent") is None


class TestInitShards:
    def test_zero_workers_builds_nothing(self):
        host = Host()

        host._init_md_shards(0)

        assert host._md_shards is None
        assert host.committed_view is None

    def test_the_pipeline_is_sized_from_the_raw_queue_and_the_known_symbols(self, monkeypatch):
        monkeypatch.setenv("HFT_MD_COMMIT_BUDGET", "17")
        engine = SimpleNamespace(process_lob_update=lambda *a, **k: None, _index_by_id={"x": 0})
        guard = Recorder()
        host = Host(
            feature_engine=engine,
            _storm_guard=guard,
            _raw_queue_size=90,
            client=SimpleNamespace(subscribed_symbols=["TXFA6", "MXFA6"]),
        )

        host._init_md_shards(3)

        pipe = host._md_shards
        assert pipe.n_workers == 3
        assert pipe._workers[0].capacity == 30
        assert pipe._budget == 17
        assert set(pipe._shard_cache) == {"TXFA6", "MXFA6"}
        assert host._md_fe_process is engine.process_lob_update
        assert host.committed_view.get_feature("none", "x") is None
        assert isinstance(host._md_sg_proxy, sharded._LoopStormGuardProxy)

    def test_symbols_the_client_exposes_under_symbols_are_used_when_subscribed_ones_are_absent(self):
        host = Host(client=SimpleNamespace(symbols=("A", "B")))

        host._init_md_shards(2)

        assert set(host._md_shards._shard_cache) == {"A", "B"}

    def test_known_symbols_that_are_not_a_collection_are_ignored(self):
        host = Host(client=SimpleNamespace(subscribed_symbols="TXFA6"))

        host._init_md_shards(2)

        assert host._md_shards._shard_cache == {}

    def test_the_error_counter_child_is_prepared_once_when_the_registry_has_it(self):
        children: list[dict] = []

        class Vec:
            def labels(self, **labels: str) -> str:
                children.append(labels)
                return "child"

        host = Host(metrics_registry=SimpleNamespace(feature_plane_updates_total=Vec()))

        host._init_md_shards(1)

        assert children == [{"result": "error", "feature_set": "fs"}]
        assert host._md_feature_error_child == "child"

    def test_a_shadow_engine_is_refused_with_a_warning(self):
        host = Host(_feature_shadow_engine=object())

        with capture_logs() as logs:
            host._init_md_shards(1)

        assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["md_workers_feature_shadow_parity_skipped"]

    def test_a_client_with_a_reset_router_hook_gets_the_shard_router(self):
        routers: list[Any] = []

        class PoolClient:
            def set_reset_router(self, router: Any) -> None:
                routers.append(router)

        host = Host(client=PoolClient())

        host._init_md_shards(2)

        assert routers == [host._md_shard_route_reset]


class TestNormalize:
    def setup_method(self):
        self.worker = ShardWorker(3, 8)

    def test_a_shard_tagged_tuple_is_unwrapped_before_classification(self):
        normalizer = Recorder(normalize_tick=tick())
        host = Host(normalizer=normalizer)

        result = host._md_shard_normalize(("shard-1", {"close": 5}), self.worker)

        assert isinstance(result, TickEvent)
        assert normalizer.calls == [("normalize_tick", ({"close": 5},), {})]

    def test_a_dict_with_book_fields_goes_to_the_bidask_normalizer(self):
        event = bidask()
        normalizer = Recorder(normalize_bidask=event)
        host = Host(normalizer=normalizer)

        assert host._md_shard_normalize({"ask_price": [1]}, self.worker) is event
        assert normalizer.names() == ["normalize_bidask"]

    def test_an_object_with_book_attributes_goes_to_the_bidask_normalizer(self):
        event = bidask()
        normalizer = Recorder(normalize_bidask=event)
        host = Host(normalizer=normalizer)

        assert host._md_shard_normalize(SimpleNamespace(bid_volume=[1]), self.worker) is event
        assert normalizer.names() == ["normalize_bidask"]

    def test_an_object_with_trade_attributes_goes_to_the_tick_normalizer(self):
        event = tick()
        normalizer = Recorder(normalize_tick=event)
        host = Host(normalizer=normalizer)

        assert host._md_shard_normalize(SimpleNamespace(price=5), self.worker) is event
        assert normalizer.names() == ["normalize_tick"]

    def test_a_message_that_is_neither_book_nor_trade_is_dropped(self):
        normalizer = Recorder()
        host = Host(normalizer=normalizer)

        assert host._md_shard_normalize({"heartbeat": 1}, self.worker) is None
        assert host._md_shard_normalize(SimpleNamespace(other=1), self.worker) is None
        assert normalizer.calls == []

    def test_a_normalizer_that_returns_junk_is_dropped(self):
        host = Host(normalizer=Recorder(normalize_tick="junk"))

        assert host._md_shard_normalize({"close": 5}, self.worker) is None

    def test_a_normalizer_failure_is_counted_per_worker_and_the_metric_incremented(self):
        errors = Recorder()
        host = Host(
            normalizer=Recorder(normalize_tick=ValueError("bad tick")),
            metrics_registry=SimpleNamespace(normalize_error_total=errors),
        )

        with capture_logs() as logs:
            assert host._md_shard_normalize({"close": 5}, self.worker) is None

        assert self.worker.norm_failures == 1
        assert errors.names() == ["inc"]
        assert [(e["event"], e["worker"], e["error"]) for e in logs] == [("Normalization check failed", 3, "bad tick")]

    def test_repeated_failures_escalate_to_the_storm_guard_from_the_threshold(self):
        guard = Recorder()
        host = Host(normalizer=Recorder(normalize_tick=ValueError("bad")), _md_sg_proxy=guard)

        for _ in range(4):
            host._md_shard_normalize({"close": 5}, self.worker)

        assert [call[1] for call in guard.calls] == [(3,), (4,)]
        assert guard.names() == ["report_norm_failure"] * 2

    def test_failures_past_the_threshold_without_a_guard_are_only_counted(self):
        host = Host(normalizer=Recorder(normalize_tick=ValueError("bad")))

        for _ in range(4):
            host._md_shard_normalize({"close": 5}, self.worker)

        assert self.worker.norm_failures == 4

    def test_recovery_after_an_escalated_streak_is_reported_to_the_guard(self):
        guard = Recorder()
        host = Host(normalizer=Recorder(normalize_tick=tick()), _md_sg_proxy=guard)
        self.worker.norm_failures = 3

        assert isinstance(host._md_shard_normalize({"close": 5}, self.worker), TickEvent)

        assert self.worker.norm_failures == 0
        assert guard.names() == ["report_norm_recovery"]

    def test_recovery_from_a_short_streak_resets_quietly(self):
        guard = Recorder()
        host = Host(normalizer=Recorder(normalize_tick=tick()), _md_sg_proxy=guard)
        self.worker.norm_failures = 2

        host._md_shard_normalize({"close": 5}, self.worker)

        assert self.worker.norm_failures == 0
        assert guard.calls == []

    def test_recovery_after_an_escalated_streak_without_a_guard_still_resets(self):
        host = Host(normalizer=Recorder(normalize_tick=tick()))
        self.worker.norm_failures = 5

        host._md_shard_normalize({"close": 5}, self.worker)

        assert self.worker.norm_failures == 0


class TestFeatures:
    def setup_method(self):
        self.worker = ShardWorker(1, 8)

    def test_without_a_feature_engine_there_is_no_update(self):
        host = Host()

        assert host._md_shard_features(tick(), lob_stats(), self.worker) is None

    def test_a_classified_trade_is_fed_to_the_engine_before_the_book_stats(self):
        engine = Recorder()
        host = Host(feature_engine=engine)

        assert host._md_shard_features(tick(direction=1), None, self.worker) is None
        assert engine.calls == [("on_tick", ("TXFA6", 1_000_000, 2, 1, 800), {})]

    def test_an_unclassified_trade_and_a_bidask_event_are_not_fed_as_trades(self):
        engine = Recorder()
        host = Host(feature_engine=engine)

        host._md_shard_features(tick(direction=0), None, self.worker)
        host._md_shard_features(bidask(), None, self.worker)

        assert engine.calls == []

    def test_stats_of_an_unknown_type_produce_no_update(self):
        engine = Recorder()
        host = Host(feature_engine=engine)

        assert host._md_shard_features(bidask(), SimpleNamespace(best_bid=1), self.worker) is None
        assert engine.calls == []

    def test_the_bound_update_function_receives_the_event_stats_and_local_timestamp(self):
        engine = Recorder()
        calls: list[tuple] = []

        def process(event: Any, stats: Any, local_ts_ns: int) -> str:
            calls.append((event, stats, local_ts_ns))
            return "update"

        host = Host(feature_engine=engine, _md_fe_process=process)
        event = bidask()
        stats = lob_stats()

        assert host._md_shard_features(event, stats, self.worker) == "update"
        assert calls == [(event, stats, 20)]

    def test_tuple_stats_are_accepted_and_an_event_without_meta_uses_zero(self):
        calls: list[int] = []
        host = Host(
            feature_engine=Recorder(), _md_fe_process=lambda e, s, local_ts_ns: calls.append(local_ts_ns) or "u"
        )
        event = SimpleNamespace(meta=None)

        assert host._md_shard_features(event, (1, 2), self.worker) == "u"
        assert calls == [0]

    def test_an_engine_without_the_update_api_falls_back_to_process_lob_stats(self):
        engine = Recorder(process_lob_stats="legacy-update")
        host = Host(feature_engine=engine, _md_fe_process=None)
        stats = lob_stats()

        assert host._md_shard_features(bidask(), stats, self.worker) == "legacy-update"
        assert engine.calls == [("process_lob_stats", (stats,), {"local_ts_ns": 20})]

    def test_a_failure_below_the_threshold_is_a_counted_warning(self):
        child = Recorder()
        guard = Recorder()

        def process(event: Any, stats: Any, local_ts_ns: int) -> None:
            raise RuntimeError("feature boom")

        host = Host(
            feature_engine=Recorder(), _md_fe_process=process, _md_feature_error_child=child, _md_sg_proxy=guard
        )

        with capture_logs() as logs:
            assert host._md_shard_features(bidask(), lob_stats(), self.worker) is None

        assert self.worker.feature_failures == 1
        assert child.names() == ["inc"]
        assert guard.calls == []
        assert [(e["event"], e["log_level"], e["worker"]) for e in logs] == [
            ("feature_engine_update_failed", "warning", 1)
        ]

    def test_a_failure_at_the_threshold_is_an_error_escalated_to_the_guard(self):
        guard = Recorder()

        def process(event: Any, stats: Any, local_ts_ns: int) -> None:
            raise RuntimeError("feature boom")

        host = Host(feature_engine=Recorder(), _md_fe_process=process, _md_sg_proxy=guard)
        self.worker.feature_failures = 2

        with capture_logs() as logs:
            host._md_shard_features(bidask(), lob_stats(), self.worker)

        assert [(e["event"], e["log_level"]) for e in logs] == [("feature_engine_update_failed", "error")]
        assert guard.calls == [("report_feature_failure", (3,), {})]

    def test_a_failure_at_the_threshold_without_a_guard_is_only_logged(self):
        def process(event: Any, stats: Any, local_ts_ns: int) -> None:
            raise RuntimeError("feature boom")

        host = Host(feature_engine=Recorder(), _md_fe_process=process)
        self.worker.feature_failures = 5

        with capture_logs() as logs:
            assert host._md_shard_features(bidask(), lob_stats(), self.worker) is None

        assert self.worker.feature_failures == 6
        assert [e["log_level"] for e in logs] == ["error"]

    def test_a_success_after_failures_clears_them_and_reports_recovery(self):
        guard = Recorder()
        host = Host(feature_engine=Recorder(), _md_fe_process=lambda e, s, local_ts_ns: "ok", _md_sg_proxy=guard)
        self.worker.feature_failures = 2

        assert host._md_shard_features(bidask(), lob_stats(), self.worker) == "ok"

        assert self.worker.feature_failures == 0
        assert guard.names() == ["report_feature_recovery"]

    def test_a_success_after_failures_without_a_guard_still_clears_them(self):
        host = Host(feature_engine=Recorder(), _md_fe_process=lambda e, s, local_ts_ns: "ok")
        self.worker.feature_failures = 2

        host._md_shard_features(bidask(), lob_stats(), self.worker)

        assert self.worker.feature_failures == 0


class TestResets:
    def test_owned_symbols_are_reset_on_the_book_and_the_feature_engine(self):
        lob = Recorder()
        engine = Recorder()
        host = Host(lob=lob, feature_engine=engine)

        host._md_shard_reset_owned({"A"})

        assert lob.calls == [("reset_books_for_symbols", ({"A"},), {})]
        assert engine.calls == [("reset_symbols", ({"A"},), {})]

    def test_components_without_a_reset_api_are_left_alone(self):
        host = Host(lob=SimpleNamespace(), feature_engine=SimpleNamespace())

        host._md_shard_reset_owned({"A"})

        assert host.lob.__dict__ == {}

    def test_a_missing_book_and_engine_are_tolerated(self):
        host = Host(lob=None, feature_engine=None)

        host._md_shard_reset_owned({"A"})

        assert host.lob is None

    def test_a_committed_reset_without_a_view_is_ignored(self):
        host = Host()

        host._md_shard_reset_committed(frozenset({"A"}))

        assert host.committed_view is None

    def test_a_committed_reset_clears_the_view_for_those_symbols(self):
        host = Host()
        host.committed_view = CommittedMDView()
        host.committed_view.publish("A", snapshot("A"))
        host.committed_view.publish("B", snapshot("B"))

        host._md_shard_reset_committed(frozenset({"A"}))

        assert host.committed_view.snapshot("A") is None
        assert host.committed_view.snapshot("B") is not None

    def test_routing_a_reset_with_no_pipeline_fails_closed_and_is_logged(self):
        host = Host()

        with capture_logs() as logs:
            assert host._md_shard_route_reset({"A", "B"}) is False
            assert host._md_shard_route_reset(None) is False

        assert [e["symbols"] for e in logs] == [2, None]


class TestDropsAndCrashes:
    def test_polling_drops_without_a_pipeline_changes_nothing(self):
        host = Host(_raw_dropped_count=0)

        host._md_shard_poll_drops()

        assert host._raw_dropped_count == 0

    def test_the_drop_poller_polls_until_cancelled(self):
        polls: list[int] = []
        host = Host()
        host._md_shard_poll_drops = lambda: polls.append(1)

        async def main() -> None:
            task = asyncio.create_task(host._md_shard_drop_poller(0.001))
            await asyncio.sleep(0.02)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(main())

        assert len(polls) >= 2

    def test_a_crash_halts_the_guard_counts_the_error_and_fails_the_run_future(self):
        loop = asyncio.new_event_loop()
        try:
            future = loop.create_future()
            guard = Recorder()
            errors = Recorder()
            host = Host(
                _storm_guard=guard,
                metrics_registry=SimpleNamespace(process_raw_error_total=errors),
                _md_crash_future=future,
            )

            host._md_shard_on_crash(2, ValueError("dead"))

            assert guard.calls == [("trigger_halt", ("md_worker_crash: worker 2",), {})]
            assert errors.names() == ["inc"]
            exc = future.exception()
            assert isinstance(exc, MDWorkerCrashedError)
            assert str(exc) == "md worker 2 crashed: ValueError('dead')"
        finally:
            loop.close()

    def test_a_guard_that_cannot_halt_is_logged_and_the_future_still_fails(self):
        loop = asyncio.new_event_loop()
        try:
            future = loop.create_future()
            host = Host(_storm_guard=Recorder(trigger_halt=RuntimeError("guard offline")), _md_crash_future=future)

            with capture_logs() as logs:
                host._md_shard_on_crash(0, ValueError("dead"))

            assert [e["error"] for e in logs if e["event"] == "md_worker_crash_halt_failed"] == ["guard offline"]
            assert isinstance(future.exception(), MDWorkerCrashedError)
        finally:
            loop.close()

    def test_a_crash_with_nothing_attached_is_only_logged(self):
        host = Host()

        with capture_logs() as logs:
            host._md_shard_on_crash(1, ValueError("dead"))

        assert [e["event"] for e in logs] == ["md_worker_crash_fail_closed"]

    def test_a_crash_after_the_future_was_settled_leaves_it_untouched(self):
        loop = asyncio.new_event_loop()
        try:
            future = loop.create_future()
            future.set_result(None)
            host = Host(_md_crash_future=future)

            host._md_shard_on_crash(1, ValueError("late"))

            assert future.result() is None
        finally:
            loop.close()


class TestReconnectReset:
    def test_without_a_pipeline_the_reset_cannot_be_applied(self):
        assert Host()._md_shards_reconnect_reset() is False

    def test_a_pool_client_applies_its_pending_resets_and_reports_pipeline_health(self):
        client = Recorder()
        host = Host(client=client)
        host._md_shards = SimpleNamespace(healthy=lambda: True)

        assert host._md_shards_reconnect_reset() is True
        assert client.names() == ["_apply_pending_resets"]

    def test_a_gap_reporting_client_leaves_the_resets_to_its_own_routing(self):
        client = SimpleNamespace(get_healthy_feed_gap_s=lambda: 0.0)
        host = Host(client=client)
        host._md_shards = SimpleNamespace(healthy=lambda: False)

        assert host._md_shards_reconnect_reset() is False

    def test_a_plain_client_gets_a_reset_of_every_symbol_routed_to_the_workers(self):
        requested: list[Any] = []
        host = Host(client=SimpleNamespace())
        host._md_shards = SimpleNamespace(request_reset=lambda symbols: requested.append(symbols) or True)

        assert host._md_shards_reconnect_reset() is True
        assert requested == [None]

    def test_stale_inputs_are_drained_and_counted_after_a_successful_reset(self):
        host = Host(client=SimpleNamespace(get_healthy_feed_gap_s=lambda: 0.0))
        host._md_shards = SimpleNamespace(healthy=lambda: True, drain_stale_inputs=lambda: 3)

        with capture_logs() as logs:
            assert host._md_shards_reconnect_reset(drain_inputs=True) is True

        assert [(e["event"], e["count"]) for e in logs] == [("Drained stale md shard inputs after reconnect", 3)]

    def test_an_empty_input_queue_is_not_logged_as_a_drain(self):
        host = Host(client=SimpleNamespace(get_healthy_feed_gap_s=lambda: 0.0))
        host._md_shards = SimpleNamespace(healthy=lambda: True, drain_stale_inputs=lambda: 0)

        with capture_logs() as logs:
            assert host._md_shards_reconnect_reset(drain_inputs=True) is True

        assert logs == []

    def test_a_failed_reset_never_drains_the_inputs(self):
        host = Host(client=SimpleNamespace(get_healthy_feed_gap_s=lambda: 0.0))
        host._md_shards = SimpleNamespace(
            healthy=lambda: False, drain_stale_inputs=lambda: pytest.fail("must not drain after a failed reset")
        )

        assert host._md_shards_reconnect_reset(drain_inputs=True) is False


class TestRunSharded:
    def test_running_without_a_pipeline_is_a_programming_error(self):
        host = Host()

        with pytest.raises(RuntimeError, match="HFT_MD_WORKERS=0"):
            asyncio.run(host._run_sharded())

    def test_the_pipeline_is_stopped_when_the_run_ends_and_a_book_without_stop_is_tolerated(self):
        async def main() -> Host:
            loop = asyncio.get_running_loop()
            started: list[Any] = []

            class Lob:
                def start_metrics_worker(self, running_loop: Any) -> None:
                    started.append(running_loop)

            host = Host(loop=loop, lob=Lob())
            host._init_md_shards(1)

            async def forever() -> None:
                await asyncio.sleep(3600)

            async def connect() -> None:
                host._md_crash_future.set_result(None)

            host._monitor_loop = forever
            host._watchdog_loop = forever
            host._connect_sequence = connect

            await host._run_sharded()
            assert started == [loop]
            return host

        host = asyncio.run(main())

        assert host._md_shards.admitting is False
        assert host._md_shards.healthy() is False
