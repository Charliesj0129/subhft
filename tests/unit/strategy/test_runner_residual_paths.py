"""Residual-path tests for strategy/runner.py: helpers, registration, executors, positions and tracing."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.execution import PositionDelta
from hft_platform.contracts.strategy import TIF, IntentType, OrderIntent, RiskFeedback, Side
from hft_platform.events import GapEvent
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.strategy import runner as runner_mod
from hft_platform.strategy.runner import StrategyRunner

OPERATOR_ENV = (
    "HFT_OBS_POLICY",
    "HFT_STRATEGY_METRICS_BATCH",
    "HFT_STRATEGY_METRICS_SAMPLE_EVERY",
    "HFT_STRATEGY_CIRCUIT_THRESHOLD",
    "HFT_STRATEGY_CIRCUIT_COOLDOWN_S",
    "HFT_STRATEGY_TIMEOUT_STRIKES",
    "HFT_STRATEGY_TIMEOUT_RECOVER_S",
    "HFT_TYPED_INTENT_CHANNEL",
    "HFT_INTENT_RECORDER_ENABLED",
    "HFT_MAX_INTENTS_PER_EVENT",
    "HFT_STALE_EVENT_THRESHOLD_MS",
    "HFT_QUEUE_FULL_HALT_THRESHOLD",
    "HFT_BUS_BATCH_SIZE",
)

FAMILIES = (
    "strategy_latency_ns",
    "strategy_intents_total",
    "strategy_events_received_total",
    "alpha_signal_events_total",
    "alpha_last_signal_ts",
    "circuit_breaker_state",
    "strategy_exceptions_total",
    "strategy_timeout_total",
    "strategy_circuit_break_total",
    "track_gate_intents_filtered_total",
    "feature_profile_compat_failures_total",
)

COUNTERS = (
    "intent_queue_full_total",
    "rejection_sink_overflow_total",
    "recorder_intent_drop_total",
    "stale_event_skip_total",
    "feature_staleness_detected_total",
)


class _Child:
    def __init__(self, labels):
        self.labels = labels
        self.calls = []

    def inc(self, amount=1):
        self.calls.append(("inc", amount))

    def set(self, value):
        self.calls.append(("set", value))

    def observe(self, value):
        self.calls.append(("observe", value))


class _Family:
    def __init__(self):
        self.children = {}

    def labels(self, **labels):
        return self.children.setdefault(tuple(sorted(labels.items())), _Child(labels))

    def child(self, **labels):
        return self.children[tuple(sorted(labels.items()))]


def _build_metrics(drop=()):
    metrics = SimpleNamespace(cap_symbol=lambda symbol: f"cap:{symbol}")
    for name in FAMILIES:
        setattr(metrics, name, _Family())
    for name in COUNTERS:
        setattr(metrics, name, _Child({}))
    for name in drop:
        delattr(metrics, name)
    return metrics


class _Channel:
    def __init__(self):
        self.objects = []
        self.typed = []

    def submit_nowait(self, intent):
        self.objects.append(intent)

    def submit_typed_nowait(self, intent):
        self.typed.append(intent)


class _Strategy:
    def __init__(self, strategy_id="s1", symbols=("TMFA6",), enabled=True, behaviour=None):
        self.strategy_id = strategy_id
        self.symbols = set(symbols) if isinstance(symbols, (set, tuple)) else symbols
        self.enabled = enabled
        self.behaviour = behaviour
        self.calls = []
        self.feedback = []

    def handle_event(self, ctx, event):
        self.calls.append((ctx, event))
        if self.behaviour is None:
            return []
        return self.behaviour(ctx, event)

    def on_risk_feedback(self, feedback):
        self.feedback.append(feedback)


def _event(symbol="TMFA6"):
    return SimpleNamespace(symbol=symbol, ts=0)


def _intent(strategy_id="s1", intent_id=1, symbol="TMFA6", side=Side.BUY, intent_type=IntentType.NEW, **extra):
    return OrderIntent(
        intent_id=intent_id,
        strategy_id=strategy_id,
        symbol=symbol,
        intent_type=intent_type,
        side=side,
        price=170_000_000,
        qty=1,
        tif=extra.pop("tif", TIF.LIMIT),
        **extra,
    )


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    for name in OPERATOR_ENV:
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "strategies.yaml"
    config.write_text("strategies: []\n")
    monkeypatch.setenv("HFT_STRATEGY_CONFIG", str(config))
    monkeypatch.setenv("HFT_STRATEGY_FEATURE_COMPAT_FAIL_FAST", "0")
    monkeypatch.setenv("HFT_STRATEGY_TIMEOUT_MS", "60000")
    (tmp_path / "symbols.yaml").write_text("symbols: []\n")


@pytest.fixture()
def make_runner(tmp_path):
    def build(metrics=None, risk_queue=None, lob_engine=None, position_store=None, recorder_queue=None):
        metrics = metrics if metrics is not None else _build_metrics()
        latency = MagicMock()
        symbols = SymbolMetadata(str(tmp_path / "symbols.yaml"))
        queue = risk_queue if risk_queue is not None else MagicMock(spec=["put_nowait"])
        with (
            patch.object(runner_mod.MetricsRegistry, "get", return_value=metrics),
            patch.object(runner_mod.LatencyRecorder, "get", return_value=latency),
        ):
            runner = StrategyRunner(
                bus=MagicMock(),
                risk_queue=queue,
                lob_engine=lob_engine,
                position_store=position_store,
                symbol_metadata=symbols,
                recorder_queue=recorder_queue,
            )
        runner.test_metrics = metrics
        runner.test_latency = latency
        runner.test_queue = queue
        return runner

    return build


class _Lock:
    def __init__(self):
        self.entered = 0

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *exc_info):
        return False


class _Sampler:
    def __init__(self, error=None):
        self.error = error
        self.emitted = []
        self.always = []

    def emit(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.emitted.append(kwargs)

    def emit_always(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.always.append(kwargs)


class _Hotpath:
    def __init__(self):
        self.feedback = []

    def on_risk_feedback(self, feedback):
        self.feedback.append(feedback)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (0, Side.BUY), (1, Side.SELL), (7, None), (-1, None)],
)
def test_feedback_side_maps_known_values_and_hides_unknown_ones(value, expected):
    assert runner_mod._feedback_side(value) is expected


def test_trace_sampler_lookup_returns_what_the_diagnostics_module_provides(monkeypatch):
    from hft_platform.diagnostics import trace as trace_mod

    sentinel = object()
    monkeypatch.setattr(trace_mod, "get_trace_sampler", lambda: sentinel)

    assert runner_mod._get_trace_sampler() is sentinel


def test_trace_sampler_lookup_is_none_when_the_diagnostics_module_cannot_provide_one(monkeypatch):
    from hft_platform.diagnostics import trace as trace_mod

    monkeypatch.delattr(trace_mod, "get_trace_sampler")

    assert runner_mod._get_trace_sampler() is None


def test_symbol_net_qty_snapshots_a_raw_position_map_under_the_fill_lock():
    lock = _Lock()
    store = SimpleNamespace(
        positions={
            "acct:s1:TMFA6": SimpleNamespace(net_qty=2),
            "acct:s2:TMFA6": SimpleNamespace(net_qty=-5),
            "acct:s1:TXFA6": SimpleNamespace(net_qty=9),
        },
        _fill_lock=lock,
    )

    assert runner_mod._get_symbol_net_qty(store, "TMFA6") == -3
    assert runner_mod._get_symbol_net_qty(store, "TMFA6", "s1") == 2
    assert runner_mod._get_symbol_net_qty(store, "TMFA6", "s9") == 0
    assert lock.entered == 3


@pytest.mark.parametrize(
    "store",
    [
        None,
        SimpleNamespace(snapshot_positions=lambda: {}),
        SimpleNamespace(positions={}),
        SimpleNamespace(),
    ],
)
def test_symbol_net_qty_is_zero_when_there_is_nothing_to_sum(store):
    assert runner_mod._get_symbol_net_qty(store, "TMFA6") == 0


def test_symbol_net_qty_prefers_the_snapshot_api_over_the_raw_map():
    store = SimpleNamespace(
        snapshot_positions=lambda: {"acct:s1:TMFA6": SimpleNamespace(net_qty=4)},
        positions={"acct:s1:TMFA6": SimpleNamespace(net_qty=100)},
    )

    assert runner_mod._get_symbol_net_qty(store, "TMFA6", "s1") == 4


def test_family_rebind_without_a_new_binding_only_drops_the_old_month(make_runner, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(runner_mod, "logger", log)
    runner = make_runner()
    subscribed = _Strategy("fam", symbols={"TMFA6", "TXFA6"})
    subscribed.contract_families = ("TMF:R1",)
    bystander = _Strategy("other", symbols={"TMFA6"})
    runner.register(subscribed)
    runner.register(bystander)

    change = SimpleNamespace(
        family="TMF:R1",
        old_ref=SimpleNamespace(display=lambda: "TMFA6"),
        new_ref=None,
    )
    runner._on_family_rebind(change)

    assert subscribed.symbols == {"TXFA6"}
    assert bystander.symbols == {"TMFA6"}
    log.info.assert_any_call(
        "strategy_family_rebind",
        strategy_id="fam",
        family="TMF:R1",
        new_ref=None,
    )


def test_family_rebind_moves_a_subscription_from_the_old_month_to_the_new_one(make_runner):
    runner = make_runner()
    strategy = _Strategy("fam", symbols={"TMFA6"})
    strategy.contract_families = ("TMF:R1",)
    runner.register(strategy)

    runner._on_family_rebind(
        SimpleNamespace(
            family="TMF:R1",
            old_ref=SimpleNamespace(display=lambda: "TMFA6"),
            new_ref=SimpleNamespace(display=lambda: "TMFB6"),
        )
    )

    assert strategy.symbols == {"TMFB6"}


@pytest.mark.asyncio
async def test_rejection_consumer_mirrors_feedback_to_the_hotpath_after_the_strategy(make_runner):
    runner = make_runner()
    strategy = _Strategy("s1")
    order = []
    strategy.on_risk_feedback = lambda fb: order.append(("strategy", fb))
    hotpath = _Hotpath()
    hotpath.on_risk_feedback = lambda fb: order.append(("hotpath", fb))
    runner.hotpath_assembly = hotpath
    runner.register(strategy)
    queue: asyncio.Queue = asyncio.Queue()
    runner.set_rejection_queue(queue)
    feedback = RiskFeedback(
        intent_id=7, strategy_id="s1", symbol="TMFA6", reason_code="STORM", timestamp_ns=1, side=Side.BUY
    )

    task = asyncio.create_task(runner._run_rejection_consumer())
    queue.put_nowait(feedback)
    await queue.join()
    task.cancel()
    await task

    assert order == [("strategy", feedback), ("hotpath", feedback)]


@pytest.mark.asyncio
async def test_rejection_consumer_does_not_touch_the_hotpath_for_an_unknown_strategy(make_runner, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(runner_mod, "logger", log)
    runner = make_runner()
    hotpath = _Hotpath()
    runner.hotpath_assembly = hotpath
    runner.register(_Strategy("s1"))
    queue: asyncio.Queue = asyncio.Queue()
    runner.set_rejection_queue(queue)
    feedback = RiskFeedback(intent_id=7, strategy_id="ghost", symbol="TMFA6", reason_code="X", timestamp_ns=1)

    task = asyncio.create_task(runner._run_rejection_consumer())
    queue.put_nowait(feedback)
    await queue.join()
    task.cancel()
    await task

    assert hotpath.feedback == []
    log.warning.assert_called_once_with("rejection_feedback_unknown_strategy", strategy_id="ghost")


class _Ring:
    def __init__(self, name):
        self.name = name

    def get(self, seq):
        return (self.name, seq)


def _drain_bus(kinds, rings=True, buffer=None, size=8):
    return SimpleNamespace(
        size=size,
        _kind_ring=kinds,
        _tick_ring=_Ring("tick") if rings else None,
        _bidask_ring=_Ring("bidask") if rings else None,
        _lobstats_ring=_Ring("lobstats") if rings else None,
        buffer=buffer,
    )


@pytest.mark.asyncio
async def test_drain_reads_each_event_from_the_ring_its_kind_names(make_runner):
    runner = make_runner()
    runner.bus = _drain_bus([0, 1, 2, 3, 0, 0, 0, 0], buffer=["b0", "b1", "b2", "b3", "buf4", "b5", "b6", "b7"])
    seen = []

    async def record(event):
        seen.append(event)

    runner.process_event = record
    runner._consumer_seq = 0

    drained, skipped = await runner.drain_to_cursor(4, timeout_s=5.0)

    assert (drained, skipped) == (4, 0)
    assert seen == [("tick", 1), ("bidask", 2), ("lobstats", 3), "buf4"]


@pytest.mark.asyncio
async def test_drain_falls_back_to_the_buffer_when_the_named_ring_is_absent(make_runner):
    runner = make_runner()
    runner.bus = _drain_bus(
        [0, 1, 2, 3, 0, 0, 0, 0], rings=False, buffer=["b0", "b1", "b2", "b3", "b4", "b5", "b6", "b7"]
    )
    seen = []

    async def record(event):
        seen.append(event)

    runner.process_event = record
    runner._consumer_seq = 0

    drained, skipped = await runner.drain_to_cursor(3, timeout_s=5.0)

    assert (drained, skipped) == (3, 0)
    assert seen == ["b1", "b2", "b3"]


@pytest.mark.asyncio
async def test_drain_without_a_kind_ring_reads_the_buffer_and_skips_missing_slots(make_runner):
    runner = make_runner()
    runner.bus = _drain_bus(None, buffer=["b0", "b1", None, "b3", None, None, None, None])
    seen = []

    async def record(event):
        seen.append(event)

    runner.process_event = record
    runner._consumer_seq = 0

    drained, skipped = await runner.drain_to_cursor(3, timeout_s=5.0)

    assert (drained, skipped) == (2, 0)
    assert seen == ["b1", "b3"]


@pytest.mark.asyncio
async def test_drain_reports_what_is_left_when_the_deadline_has_passed(make_runner):
    runner = make_runner()
    runner.bus = _drain_bus(None, buffer=["b"] * 8)
    runner.process_event = MagicMock()
    runner._consumer_seq = 0

    drained, skipped = await runner.drain_to_cursor(5, timeout_s=-1.0)

    assert (drained, skipped) == (0, 5)
    runner.process_event.assert_not_called()


@pytest.mark.asyncio
async def test_drain_returns_nothing_when_the_consumer_is_already_at_the_target(make_runner):
    runner = make_runner()
    runner._consumer_seq = 9

    assert await runner.drain_to_cursor(9, timeout_s=1.0) == (0, 0)
    assert await runner.drain_to_cursor(4, timeout_s=1.0) == (0, 0)


@pytest.mark.asyncio
async def test_drain_counts_only_events_that_processed_cleanly(make_runner, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(runner_mod, "logger", log)
    runner = make_runner()
    runner.bus = _drain_bus(None, buffer=["b0", "ok1", "bad", "ok3", None, None, None, None])
    seen = []

    async def record(event):
        if event == "bad":
            raise RuntimeError("boom")
        seen.append(event)

    runner.process_event = record
    runner._consumer_seq = 0

    drained, skipped = await runner.drain_to_cursor(3, timeout_s=5.0)

    assert (drained, skipped) == (2, 0)
    assert seen == ["ok1", "ok3"]
    log.warning.assert_called_once_with("drain_to_cursor: process_event error", seq=2, error="boom")


def test_symbol_resolution_ignores_blank_entries_and_non_string_parameters(make_runner):
    runner = make_runner()
    runner.symbol_metadata.alias_to_actual.update({"TXFR1": "TXFA6"})
    strategy = _Strategy("s1", symbols=["", None, "TXFR1", "2330"])
    strategy.signal_symbol = "TXFR1"
    strategy.hedge_symbol = None
    strategy.lot_symbol = 5
    runner.register(strategy)

    assert strategy.symbols == {"TXFA6", "2330"}
    assert strategy.signal_symbol == "TXFA6"
    assert strategy.hedge_symbol is None
    assert strategy.lot_symbol == 5


def test_symbol_alias_resolution_is_a_noop_without_an_alias_map(make_runner):
    runner = make_runner()
    strategy = _Strategy("s1", symbols={"TXFR1"})
    strategy.signal_symbol = "TXFR1"
    runner.register(strategy)

    runner.resolve_symbol_aliases()

    assert strategy.symbols == {"TXFR1"}
    assert strategy.signal_symbol == "TXFR1"


def test_resolving_aliases_later_rewrites_both_symbols_and_symbol_parameters(make_runner):
    runner = make_runner()
    strategy = _Strategy("s1", symbols={"TXFR1"})
    strategy.signal_symbol = "TXFR1"
    strategy.hedge_symbol = None
    runner.register(strategy)
    runner.symbol_metadata.alias_to_actual.update({"TXFR1": "TXFA6"})

    runner.resolve_symbol_aliases()

    assert strategy.symbols == {"TXFA6"}
    assert strategy.signal_symbol == "TXFA6"
    assert strategy.hedge_symbol is None


def _committed_view():
    return SimpleNamespace(
        get_book_snapshot=lambda symbol: ("book", symbol),
        get_l1_scaled=lambda symbol: ("l1", symbol),
        get_feature_tuple=lambda symbol: ("tuple", symbol),
        get_feature=lambda symbol, feature_id: ("feature", symbol, feature_id),
        get_feature_view=lambda symbol: ("view", symbol),
        last_update_ns=lambda symbol: 0,
    )


def test_binding_a_committed_view_rebuilds_executors_so_contexts_read_the_view(make_runner):
    runner = make_runner()
    strategy = _Strategy("s1")
    runner.register(strategy)
    old_ctx = runner._strat_executors[0][1]
    version_before = runner._strategies_version

    runner.bind_committed_md_view(_committed_view())

    ctx = runner._strat_executors[0][1]
    assert ctx is not old_ctx
    assert ctx.get_l1_scaled("TMFA6") == ("l1", "TMFA6")
    assert ctx.get_feature("TMFA6", "ofi") == ("feature", "TMFA6", "ofi")
    assert ctx.get_feature_view("TMFA6") == ("view", "TMFA6")
    assert ctx.get_feature_tuple("TMFA6") == ("tuple", "TMFA6")
    assert ctx.is_feature_stale("TMFA6", max_age_ns=1) is True
    assert runner._strat_executors[0][0] is strategy
    assert runner._strategies_version == version_before + 1
    assert runner._executors_version == runner._strategies_version
    assert runner._strat_index == {"s1": [0]}


def test_binding_a_committed_view_with_no_strategies_only_swaps_the_sources(make_runner):
    runner = make_runner()
    view = _committed_view()
    version_before = runner._strategies_version

    runner.bind_committed_md_view(view)

    assert runner._strat_executors == []
    assert runner._strategies_version == version_before
    assert runner._lob_l1_source is view.get_l1_scaled
    assert runner._lob_snapshot_source is view.get_book_snapshot
    assert runner._feature_tuple_source is view.get_feature_tuple
    assert runner._feature_value_source is view.get_feature
    assert runner._feature_view_source is view.get_feature_view
    assert runner._feature_staleness_source is view.last_update_ns


def test_flushing_pending_metrics_publishes_each_total_once_and_resets_it(make_runner):
    runner = make_runner()
    metrics = runner.test_metrics
    runner.register(_Strategy("busy"))
    runner.register(_Strategy("idle"))
    runner._strategy_pending_intents["busy"] = 5
    runner._strategy_pending_alpha_intent["busy"] = 2
    runner._strategy_pending_alpha_flat["busy"] = 3

    runner._flush_pending_strategy_metrics()

    assert metrics.strategy_intents_total.child(strategy="busy").calls == [("inc", 5)]
    assert metrics.alpha_signal_events_total.child(strategy="busy", outcome="intent").calls == [("inc", 2)]
    assert metrics.alpha_signal_events_total.child(strategy="busy", outcome="flat").calls == [("inc", 3)]
    assert metrics.strategy_intents_total.child(strategy="idle").calls == []
    assert metrics.alpha_signal_events_total.child(strategy="idle", outcome="intent").calls == []
    assert metrics.alpha_signal_events_total.child(strategy="idle", outcome="flat").calls == []
    assert runner._strategy_pending_intents == {"busy": 0, "idle": 0}
    assert runner._strategy_pending_alpha_intent == {"busy": 0, "idle": 0}
    assert runner._strategy_pending_alpha_flat == {"busy": 0, "idle": 0}


def test_flushing_without_metrics_discards_the_pending_totals(make_runner):
    runner = make_runner()
    runner.register(_Strategy("busy"))
    runner._strategy_pending_intents["busy"] = 5
    runner._strategy_pending_alpha_intent["busy"] = 2
    runner._strategy_pending_alpha_flat["busy"] = 3
    runner.metrics = None

    runner._flush_pending_strategy_metrics()

    assert runner._strategy_pending_intents == {}
    assert runner._strategy_pending_alpha_intent == {}
    assert runner._strategy_pending_alpha_flat == {}


def test_flushing_skips_totals_whose_metric_child_is_missing(make_runner):
    metrics = _build_metrics(drop=("alpha_signal_events_total",))
    runner = make_runner(metrics=metrics)
    runner.register(_Strategy("busy"))
    runner._strategy_pending_intents["busy"] = 4
    runner._strategy_pending_alpha_intent["busy"] = 2
    runner._strategy_pending_alpha_flat["busy"] = 1

    runner._flush_pending_strategy_metrics()

    assert metrics.strategy_intents_total.child(strategy="busy").calls == [("inc", 4)]
    assert runner._strategy_pending_alpha_intent["busy"] == 0
    assert runner._strategy_pending_alpha_flat["busy"] == 0


@pytest.mark.parametrize(
    ("dropped", "expect_intent", "expect_flat", "expect_ts"),
    [
        (("alpha_signal_events_total",), False, False, True),
        (("alpha_last_signal_ts",), True, True, False),
        (("alpha_signal_events_total", "alpha_last_signal_ts"), False, False, False),
        ((), True, True, True),
    ],
)
def test_executor_entry_caches_only_the_alpha_children_whose_family_exists(
    make_runner, dropped, expect_intent, expect_flat, expect_ts
):
    metrics = _build_metrics(drop=dropped)
    runner = make_runner(metrics=metrics)
    runner.register(_Strategy("s1"))

    _strategy, _ctx, lat_m, int_m, alpha_intent_m, alpha_flat_m, alpha_ts_g = runner._strat_executors[0]

    assert lat_m is metrics.strategy_latency_ns.child(strategy="s1")
    assert int_m is metrics.strategy_intents_total.child(strategy="s1")
    assert (alpha_intent_m is not None) is expect_intent
    assert (alpha_flat_m is not None) is expect_flat
    assert (alpha_ts_g is not None) is expect_ts
    if expect_intent:
        assert alpha_intent_m is metrics.alpha_signal_events_total.child(strategy="s1", outcome="intent")
        assert alpha_flat_m is metrics.alpha_signal_events_total.child(strategy="s1", outcome="flat")
    if expect_ts:
        assert alpha_ts_g is metrics.alpha_last_signal_ts.child(strategy="s1")


def test_executor_entry_without_an_events_family_has_no_event_counter(make_runner):
    metrics = _build_metrics(drop=("strategy_events_received_total",))
    runner = make_runner(metrics=metrics)

    runner.register(_Strategy("s1"))

    assert runner._events_received_metrics == {}


def test_executor_entry_caches_the_per_strategy_event_counter(make_runner):
    runner = make_runner()

    runner.register(_Strategy("s1"))

    assert runner._events_received_metrics["s1"] is runner.test_metrics.strategy_events_received_total.child(
        strategy_id="s1"
    )


def test_executor_entry_survives_a_failing_event_counter_family(make_runner):
    metrics = _build_metrics()

    def explode(**labels):
        raise RuntimeError("registry offline")

    metrics.strategy_events_received_total.labels = explode
    runner = make_runner(metrics=metrics)

    runner.register(_Strategy("s1"))

    assert runner._events_received_metrics == {}
    assert runner._strat_executors[0][3] is metrics.strategy_intents_total.child(strategy="s1")
    assert runner._strat_executors[0][4] is metrics.alpha_signal_events_total.child(strategy="s1", outcome="intent")


@pytest.mark.parametrize("error", [TypeError("bad label"), ValueError("bad label")])
def test_a_failing_alpha_family_clears_every_alpha_child_and_is_logged(make_runner, monkeypatch, error):
    log = MagicMock()
    monkeypatch.setattr(runner_mod, "logger", log)
    metrics = _build_metrics()

    def explode(**labels):
        raise error

    metrics.alpha_last_signal_ts.labels = explode
    runner = make_runner(metrics=metrics)

    runner.register(_Strategy("s1"))

    _strategy, _ctx, lat_m, int_m, alpha_intent_m, alpha_flat_m, alpha_ts_g = runner._strat_executors[0]
    assert (alpha_intent_m, alpha_flat_m, alpha_ts_g) == (None, None, None)
    assert lat_m is metrics.strategy_latency_ns.child(strategy="s1")
    assert int_m is metrics.strategy_intents_total.child(strategy="s1")
    log.debug.assert_called_once_with("alpha_metrics_init_failed", strategy="s1", error=str(error))


def test_an_executor_without_metrics_has_no_metric_children(make_runner):
    runner = make_runner()
    runner.metrics = None

    entry = runner._build_executor_entry(_Strategy("s1"))

    assert entry[2:] == (None, None, None, None, None)
    assert entry[1].strategy_id == "s1"


def test_executor_list_match_requires_the_same_strategy_objects_in_order(make_runner):
    runner = make_runner()
    first = _Strategy("a")
    second = _Strategy("b")
    runner.register(first)
    runner.register(second)

    assert runner._executors_match_strategy_list() is True

    runner.strategies = [second, first]
    assert runner._executors_match_strategy_list() is False

    runner.strategies = [first]
    assert runner._executors_match_strategy_list() is False

    runner.strategies = [first, _Strategy("b")]
    assert runner._executors_match_strategy_list() is False


@pytest.mark.parametrize("error", [TypeError("no tick"), ValueError("no tick")])
def test_a_failing_tick_size_lookup_disables_the_scale_guard(make_runner, error):
    runner = make_runner()

    def explode(symbol):
        raise error

    runner.symbol_metadata = SimpleNamespace(tick_size_scaled=explode)

    intent = runner._intent_factory("s1", "TMFA6", Side.BUY, 5, 1, TIF.LIMIT, IntentType.NEW)

    assert intent.price == 5


def test_the_scale_guard_rejects_an_under_scaled_new_price_but_not_a_cancel(make_runner):
    runner = make_runner()
    runner.symbol_metadata = SimpleNamespace(tick_size_scaled=lambda symbol: 10_000)

    with pytest.raises(ValueError, match="under-scaled price rejected"):
        runner._intent_factory("s1", "TMFA6", Side.BUY, 505, 1, TIF.LIMIT, IntentType.NEW)
    with pytest.raises(ValueError, match="under-scaled price rejected"):
        runner._intent_factory("s1", "TMFA6", Side.BUY, 9_999, 1, TIF.LIMIT, IntentType.AMEND)

    accepted = runner._intent_factory("s1", "TMFA6", Side.BUY, 10_000, 1, TIF.LIMIT, IntentType.NEW)
    cancel = runner._intent_factory("s1", "TMFA6", Side.BUY, 0, 0, TIF.LIMIT, IntentType.CANCEL, "oid-1")
    assert accepted.price == 10_000
    assert cancel.price == 0
    assert cancel.target_order_id == "oid-1"


def test_an_explicit_source_timestamp_overrides_the_current_events_for_object_intents(make_runner):
    runner = make_runner()
    runner._current_source_ts_ns = 999

    explicit = runner._intent_factory(
        "s1", "TMFA6", Side.BUY, 170_000_000, 1, TIF.LIMIT, IntentType.NEW, source_ts_ns=123
    )
    inherited = runner._intent_factory("s1", "TMFA6", Side.BUY, 170_000_000, 1, TIF.LIMIT, IntentType.NEW)

    assert explicit.source_ts_ns == 123
    assert inherited.source_ts_ns == 999


def test_an_explicit_source_timestamp_overrides_the_current_events_for_typed_intents(make_runner):
    runner = make_runner(risk_queue=_Channel())
    runner._current_source_ts_ns = 999
    runner._current_trace_id = "tick:5"

    explicit = runner._intent_factory(
        "s1",
        "TMFA6",
        Side.SELL,
        170_000_000,
        2,
        TIF.IOC,
        IntentType.NEW,
        source_ts_ns=123,
        trace_id="own:1",
        price_type="MKT",
    )
    inherited = runner._intent_factory("s1", "TMFA6", Side.SELL, 170_000_000, 2, TIF.IOC, IntentType.NEW)

    assert explicit[0] == "typed_intent_v1"
    assert (explicit[11], explicit[13], explicit[17]) == (123, "own:1", "MKT")
    assert (inherited[11], inherited[13], inherited[17]) == (999, "tick:5", "LMT")
    assert (explicit[2], explicit[3], explicit[4], explicit[5], explicit[6], explicit[7], explicit[8]) == (
        "s1",
        "TMFA6",
        int(IntentType.NEW),
        int(Side.SELL),
        170_000_000,
        2,
        int(TIF.IOC),
    )


def test_an_event_without_a_trace_id_gets_one_derived_from_tag_symbol_time_and_counter(make_runner):
    runner = make_runner()
    runner._current_trace_tag = "tick"
    runner._current_event_seq = 41
    runner._current_trace_id = ""

    intent = runner._intent_factory("s1", "TMFA6", Side.BUY, 170_000_000, 1, TIF.LIMIT, IntentType.NEW, source_ts_ns=77)

    assert intent.trace_id == "tick:TMFA6:77:41"


class _PlainStore:
    def __init__(self, positions, recovery=None, lock=None):
        self.positions = positions
        if recovery is not None:
            self._recovery_positions = recovery
        if lock is not None:
            self._fill_lock = lock


def test_positions_come_from_the_snapshot_api_when_the_store_offers_no_atomic_one(make_runner):
    store = SimpleNamespace(
        snapshot_positions=lambda: {"acct:s1:TMFA6": SimpleNamespace(net_qty=3), "acct:s1:TXFA6": 2}
    )
    runner = make_runner(position_store=store)

    assert runner._build_positions_by_strategy() == {"s1": {"TMFA6": 3, "TXFA6": 2}}


def test_positions_are_empty_when_the_store_holds_no_dict(make_runner):
    runner = make_runner(position_store=SimpleNamespace(positions=None))

    assert runner._build_positions_by_strategy() == {}


def test_position_keys_that_do_not_name_a_strategy_land_in_the_wildcard_bucket(make_runner):
    store = _PlainStore(
        {
            "acct:s1:TMFA6": SimpleNamespace(net_qty=3),
            "acct:TXFA6": SimpleNamespace(net_qty=2),
            "RAW": 7,
            "free-form": SimpleNamespace(strategy_id="s2", symbol="MXFA6", net_qty=-1),
        }
    )
    runner = make_runner(position_store=store)

    result = runner._build_positions_by_strategy()

    assert result == {"s1": {"TMFA6": 3}, "s2": {"MXFA6": -1}, "*": {"acct:TXFA6": 2, "RAW": 7}}
    assert runner._position_key_cache == {"acct:s1:TMFA6": ("s1", "TMFA6")}


def test_unmerged_recovery_positions_are_added_to_the_right_buckets(make_runner):
    store = _PlainStore(
        {"acct:s1:TMFA6": SimpleNamespace(net_qty=3)},
        recovery={
            "acct:s1:TMFA6": {"net_qty": 2},
            "acct:s2:MXFA6": {"net_qty": -4},
            "acct:TXFA6": {"net_qty": 4},
            "TXFB6": {"net_qty": 1},
            "acct:s3:TMFA6": {"net_qty": 0},
            "acct:s4:TMFA6": "not-a-dict",
        },
    )
    runner = make_runner(position_store=store)

    result = runner._build_positions_by_strategy()

    assert result == {"s1": {"TMFA6": 5}, "s2": {"MXFA6": -4}, "*": {"TXFA6": 4, "TXFB6": 1}}


def test_recovery_positions_are_snapshotted_under_the_fill_lock(make_runner):
    lock = _Lock()
    store = _PlainStore({}, recovery={"acct:s1:TMFA6": {"net_qty": 2}}, lock=lock)
    runner = make_runner(position_store=store)

    result = runner._build_positions_by_strategy()

    assert result == {"s1": {"TMFA6": 2}}
    assert lock.entered == 2


def test_the_atomic_snapshot_is_the_only_source_when_the_store_offers_one(make_runner):
    store = SimpleNamespace(
        snapshot_positions_with_recovery=lambda: (
            {"acct:s1:TMFA6": SimpleNamespace(net_qty=1)},
            {"acct:s1:TMFA6": {"net_qty": 6}},
        ),
        _recovery_positions={"acct:s1:TMFA6": {"net_qty": 100}},
    )
    runner = make_runner(position_store=store)
    assert runner._build_positions_by_strategy() == {"s1": {"TMFA6": 7}}

    empty_recovery = SimpleNamespace(
        snapshot_positions_with_recovery=lambda: ({"acct:s1:TMFA6": SimpleNamespace(net_qty=1)}, {}),
        _recovery_positions={"acct:s1:TMFA6": {"net_qty": 100}},
    )
    runner.position_store = empty_recovery
    assert runner._build_positions_by_strategy() == {"s1": {"TMFA6": 1}}


def test_positions_are_empty_without_a_store(make_runner):
    assert make_runner()._build_positions_by_strategy() == {}


@pytest.mark.parametrize("method", ["_emit_trace", "_emit_trace_always"])
def test_trace_emission_forwards_stage_trace_id_and_payload(make_runner, method):
    runner = make_runner()
    sampler = _Sampler()
    runner._trace_sampler = sampler

    getattr(runner, method)("stage_x", "tick:9", {"k": 1})
    getattr(runner, method)("stage_y", None, {"k": 2})

    expected = [
        {"stage": "stage_x", "trace_id": "tick:9", "payload": {"k": 1}},
        {"stage": "stage_y", "trace_id": "", "payload": {"k": 2}},
    ]
    assert (sampler.emitted if method == "_emit_trace" else sampler.always) == expected
    assert (sampler.always if method == "_emit_trace" else sampler.emitted) == []


@pytest.mark.parametrize("method", ["_emit_trace", "_emit_trace_always"])
def test_trace_emission_without_a_sampler_is_a_noop(make_runner, method):
    runner = make_runner()
    runner._trace_sampler = None

    assert getattr(runner, method)("stage_x", "tick:9", {"k": 1}) is None


@pytest.mark.parametrize("method", ["_emit_trace", "_emit_trace_always"])
@pytest.mark.parametrize("error", [TypeError("bad payload"), ValueError("bad payload")])
def test_trace_emission_failures_are_logged_and_never_raised(make_runner, monkeypatch, method, error):
    log = MagicMock()
    monkeypatch.setattr(runner_mod, "logger", log)
    runner = make_runner()
    runner._trace_sampler = _Sampler(error=error)

    assert getattr(runner, method)("stage_x", "tick:9", {"k": 1}) is None

    log.debug.assert_called_once_with("trace_emit_failed", error="bad payload")


@pytest.mark.parametrize(
    "event",
    [
        ("tick", 1),
        ("tick", 1, 2),
        ("typed_intent_v1", 1, 2, 3),
        ("tick", 1, 2, 3, 4, 5, 6, "not-a-time"),
        ("tick", 1, 2, 3, 4, 5, 6, [1]),
        ("tick", 1, 2, 3, 4, 5, 6, None),
        ("bidask", 1, 2, 3, "not-a-time"),
        ("lobstats", 1, {}),
        SimpleNamespace(local_ts="not-a-time"),
        SimpleNamespace(local_ts=[3]),
        SimpleNamespace(ts="not-a-time"),
        SimpleNamespace(ts=[3]),
        SimpleNamespace(ts=0),
        SimpleNamespace(),
    ],
)
def test_an_unreadable_event_timestamp_falls_back_to_the_clock(make_runner, monkeypatch, event):
    monkeypatch.setattr(runner_mod.timebase, "now_ns", lambda: 777)
    runner = make_runner()

    source_ts_ns, trace_id = runner._extract_event_trace(event)

    assert (source_ts_ns, trace_id) == (777, "")


@pytest.mark.parametrize(
    ("event", "expected_ts", "expected_tag"),
    [
        (("tick", 1, 2, 3, 4, 5, 6, 1234), 1234, "tick"),
        (("bidask", 1, 2, 3, 4321), 4321, "bidask"),
        (("lobstats", 1, 555), 555, "lobstats"),
        (SimpleNamespace(local_ts=88, ts=99), 88, "SimpleNamespace"),
        (SimpleNamespace(ts=99), 99, "SimpleNamespace"),
    ],
)
def test_a_readable_event_timestamp_is_used_and_the_event_tag_recorded(
    make_runner, monkeypatch, event, expected_ts, expected_tag
):
    monkeypatch.setattr(runner_mod.timebase, "now_ns", lambda: 777)
    runner = make_runner()
    seq_before = runner._current_event_seq

    source_ts_ns, trace_id = runner._extract_event_trace(event)

    assert (source_ts_ns, trace_id) == (expected_ts, "")
    assert runner._current_trace_tag == expected_tag
    assert runner._current_event_seq == seq_before + 1


def test_an_event_with_metadata_carries_its_sequence_into_the_trace_id(make_runner):
    runner = make_runner()
    event = SimpleNamespace(meta=SimpleNamespace(local_ts=0, source_ts=42, seq=9, topic="tick"))

    assert runner._extract_event_trace(event) == (42, "tick:9")
    assert runner._current_trace_tag == "tick"

    no_seq = SimpleNamespace(meta=SimpleNamespace(local_ts=11, source_ts=42, seq=None))
    assert runner._extract_event_trace(no_seq) == (11, "")
    assert runner._current_trace_tag == "event"


class _PipelineHotpath:
    def __init__(self, strategy, drops=False):
        self.strategy = strategy
        self.drops = drops
        self.calls = []

    def before_event(self, event, eligible, track_gate):
        self.calls.append(("before", eligible, track_gate))
        return "before-token"

    def on_strategy_skipped(self, strategy):
        self.calls.append(("skipped", strategy.strategy_id))

    def policy_blocked(self, strategy):
        self.calls.append(("policy_blocked", strategy.strategy_id))

    def on_event_skipped(self, event):
        self.calls.append(("event_skipped", event))

    def after_strategy(self, strategy, event, intents, before):
        self.calls.append(("after", list(intents), before))
        return self.drops

    def after_event(self, event):
        self.calls.append(("event_done",))


class _Governor:
    def __init__(self, quarantined=()):
        self.quarantined = set(quarantined)

    def is_quarantined(self, strategy_id):
        return strategy_id in self.quarantined

    async def quarantine_async(self, strategy_id, reason):
        return SimpleNamespace(reason=reason)


class _Gate:
    def __init__(self, phase_error=None, symbol_to_track=None):
        self.phase_error = phase_error
        self.symbol_to_track = symbol_to_track or {}

    def get_phase(self, symbol):
        if self.phase_error is not None:
            raise self.phase_error
        return SimpleNamespace(name="CLOSE_ONLY")


class _Bare:
    def __init__(self, strategy_id="bare", behaviour=None):
        self.strategy_id = strategy_id
        self.symbols = {"TMFA6"}
        self.enabled = True
        self.behaviour = behaviour

    def handle_event(self, ctx, event):
        return self.behaviour(ctx, event) if self.behaviour else []


def _new_order(strategy_id="s1", intent_id=1):
    return _intent(strategy_id=strategy_id, intent_id=intent_id)


def _returns(*intents):
    return lambda ctx, event: list(intents)


def _queue_that_is_full():
    queue = MagicMock(spec=["put_nowait"])
    queue.put_nowait.side_effect = asyncio.QueueFull
    return queue


def _registered(make_runner, strategy=None, **kwargs):
    runner = make_runner(**kwargs)
    strategy = strategy or _Strategy("s1")
    runner.register(strategy)
    return runner, strategy


@pytest.mark.asyncio
async def test_a_position_delta_rebuilds_the_position_views_before_the_strategies_run(make_runner, monkeypatch):
    runner, strategy = _registered(make_runner)
    monkeypatch.setattr(runner, "_build_positions_by_strategy", lambda: {"s1": {"TMFA6": 2}})
    runner._positions_dirty = False
    seen = []
    strategy.behaviour = lambda ctx, event: seen.append(dict(ctx.positions)) or []

    await runner.process_event(PositionDelta("acct", "s1", "TMFA6", 2, 100, 0, 0, "FILL"))

    assert seen == [{"TMFA6": 2}]
    assert runner._positions_dirty is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "broken", "quarantined", "eligible", "skipped"),
    [
        (True, False, False, True, False),
        (False, False, False, False, True),
        (True, True, False, False, True),
        (True, False, True, False, True),
    ],
)
async def test_hotpath_is_told_whether_its_strategy_may_run_and_which_strategies_were_skipped(
    make_runner, enabled, broken, quarantined, eligible, skipped
):
    runner, strategy = _registered(make_runner)
    strategy.enabled = enabled
    runner._timeout_broken["s1"] = broken
    runner._timeout_broken_at_ns["s1"] = time.monotonic_ns()
    runner.strategy_governor = _Governor({"s1"} if quarantined else ())
    hotpath = _PipelineHotpath(strategy)
    runner.hotpath_assembly = hotpath

    await runner.process_event(_event())

    assert hotpath.calls[0] == ("before", eligible, runner.track_gate)
    assert (("skipped", "s1") in hotpath.calls) is skipped
    assert hotpath.calls[-1] == ("event_done",)
    ran = bool(strategy.calls)
    assert ran is (enabled and not broken and not quarantined)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_hotpath", [True, False])
async def test_the_hotpath_is_told_about_an_event_discarded_as_stale(make_runner, with_hotpath):
    runner, strategy = _registered(make_runner)
    hotpath = _PipelineHotpath(strategy)
    if with_hotpath:
        runner.hotpath_assembly = hotpath
    event = SimpleNamespace(symbol="TMFA6", ts=1)

    await runner.process_event(event)

    assert strategy.calls == []
    assert hotpath.calls == ([("event_skipped", event)] if with_hotpath else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("drops", "submitted"), [(False, 1), (True, 0)])
async def test_the_hotpath_can_withdraw_what_the_strategy_emitted(make_runner, drops, submitted):
    runner, strategy = _registered(make_runner)
    intent = _new_order()
    strategy.behaviour = _returns(intent)
    hotpath = _PipelineHotpath(strategy, drops=drops)
    runner.hotpath_assembly = hotpath

    await runner.process_event(_event())

    assert hotpath.calls[1] == ("after", [intent], "before-token")
    assert runner.test_queue.put_nowait.call_count == submitted


@pytest.mark.asyncio
@pytest.mark.parametrize("with_hotpath", [True, False])
async def test_session_phase_filtering_returns_a_rejection_to_the_strategy_and_counts_it(
    make_runner, monkeypatch, with_hotpath
):
    runner, strategy = _registered(make_runner)
    runner.track_gate = _Gate()
    intent = _new_order(intent_id=7)
    strategy.behaviour = _returns(intent)
    monkeypatch.setattr(StrategyRunner, "filter_intents_by_phase", staticmethod(lambda *a, **k: []))
    hotpath = _PipelineHotpath(strategy)
    if with_hotpath:
        runner.hotpath_assembly = hotpath

    await runner.process_event(_event())

    (feedback,) = strategy.feedback
    assert (feedback.intent_id, feedback.reason_code, feedback.side, feedback.was_approved) == (
        7,
        "TRACK_GATE_SESSION_FILTERED",
        Side.BUY,
        False,
    )
    child = runner.test_metrics.track_gate_intents_filtered_total.child(
        strategy="s1", symbol="cap:TMFA6", phase="CLOSE_ONLY"
    )
    assert child.calls == [("inc", 1)]
    assert runner.test_queue.put_nowait.call_count == 0
    if with_hotpath:
        assert ("policy_blocked", "s1") in hotpath.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["phase_lookup", "missing_family", "feedback_handler"])
async def test_a_filtering_metric_failure_never_loses_the_rejection_feedback(make_runner, monkeypatch, failure):
    metrics = _build_metrics(drop=("track_gate_intents_filtered_total",) if failure == "missing_family" else ())
    runner, strategy = _registered(make_runner, metrics=metrics)
    runner.track_gate = _Gate(phase_error=RuntimeError("no phase") if failure == "phase_lookup" else None)
    strategy.behaviour = _returns(_new_order())
    monkeypatch.setattr(StrategyRunner, "filter_intents_by_phase", staticmethod(lambda *a, **k: []))
    delivered = []
    if failure == "feedback_handler":

        def explode(feedback):
            delivered.append(feedback)
            raise RuntimeError("handler down")

        strategy.on_risk_feedback = explode

    await runner.process_event(_event())

    assert len(strategy.feedback) + len(delivered) == 1
    assert runner.test_queue.put_nowait.call_count == 0


@pytest.mark.asyncio
async def test_an_event_addressed_to_an_unknown_strategy_reaches_nobody(make_runner):
    runner = make_runner()
    first, second = _Strategy("s1"), _Strategy("s2")
    runner.register(first)
    runner.register(second)

    await runner.process_event(SimpleNamespace(symbol="TMFA6", ts=0, strategy_id="ghost"))
    assert first.calls == [] and second.calls == []

    await runner.process_event(SimpleNamespace(symbol="TMFA6", ts=0, strategy_id="s2"))
    assert first.calls == [] and len(second.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("metrics_mode", ["full", "no_metrics", "no_families", "gauge_fails"])
async def test_repeated_timeouts_open_the_breaker_and_report_it_when_metrics_exist(make_runner, metrics_mode):
    drop = ("strategy_timeout_total", "strategy_circuit_break_total") if metrics_mode == "no_families" else ()
    runner, strategy = _registered(make_runner, metrics=_build_metrics(drop=drop))
    runner._timeout_ns = -1
    runner._timeout_strikes_limit = 2
    hotpath = _PipelineHotpath(strategy)
    runner.hotpath_assembly = hotpath
    if metrics_mode == "no_metrics":
        runner.metrics = None
    if metrics_mode == "gauge_fails":
        runner.metrics.circuit_breaker_state.labels = MagicMock(side_effect=RuntimeError("gauge down"))

    await runner.process_event(_event())
    assert runner._timeout_broken.get("s1", False) is False
    await runner.process_event(_event())

    assert runner._timeout_consecutive["s1"] == 2
    assert runner._timeout_broken["s1"] is True
    assert hotpath.calls.count(("skipped", "s1")) == 1
    if metrics_mode == "full":
        metrics = runner.test_metrics
        assert metrics.strategy_timeout_total.child(strategy_name="s1").calls == [("inc", 1), ("inc", 1)]
        assert metrics.strategy_circuit_break_total.child(strategy_name="s1").calls == [("inc", 1)]
        assert metrics.circuit_breaker_state.child(component="runner:s1").calls == [("set", 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("metrics_mode", ["full", "no_metrics", "gauge_fails"])
async def test_a_timed_out_breaker_closes_again_after_the_recovery_period(make_runner, metrics_mode):
    runner, strategy = _registered(make_runner)
    runner._timeout_broken["s1"] = True
    runner._timeout_consecutive["s1"] = 5
    runner._timeout_broken_at_ns["s1"] = time.monotonic_ns() - runner._timeout_recover_ns - 1
    if metrics_mode == "no_metrics":
        runner.metrics = None
    if metrics_mode == "gauge_fails":
        runner.metrics.circuit_breaker_state.labels = MagicMock(side_effect=RuntimeError("gauge down"))

    await runner.process_event(_event())

    assert runner._timeout_broken["s1"] is False
    assert runner._timeout_consecutive["s1"] == 0
    assert len(strategy.calls) == 1
    if metrics_mode == "full":
        assert runner.test_metrics.circuit_breaker_state.child(component="runner:s1").calls == [("set", 0)]


@pytest.mark.asyncio
async def test_a_gap_event_neither_counts_as_a_timeout_nor_resets_the_strike_count(make_runner):
    runner, strategy = _registered(make_runner)
    runner._timeout_consecutive["s1"] = 2
    gap = GapEvent(missed_count=3, first_missed_seq=1, last_missed_seq=3, ts=0)

    await runner.process_event(gap)
    assert runner._timeout_consecutive["s1"] == 2

    await runner.process_event(_event())
    assert runner._timeout_consecutive["s1"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", ["child_fails", "not_cached"])
async def test_the_event_counter_is_best_effort(make_runner, cache):
    runner, strategy = _registered(make_runner)
    if cache == "child_fails":
        runner._events_received_metrics["s1"] = SimpleNamespace(inc=MagicMock(side_effect=RuntimeError("down")))
    else:
        runner._events_received_metrics.clear()

    await runner.process_event(_event())

    assert len(strategy.calls) == 1


@pytest.mark.asyncio
async def test_a_failing_strategy_is_isolated_degraded_then_halted_even_without_metrics(make_runner):
    runner, strategy = _registered(make_runner)
    runner.metrics = None
    runner.strategy_governor = _Governor()
    runner._circuit_threshold = 2
    healthy = _Strategy("s2")
    runner.register(healthy)

    def explode(ctx, event):
        raise RuntimeError("strategy bug")

    strategy.behaviour = explode

    await runner.process_event(_event())
    assert runner._circuit_states["s1"] == "degraded"
    await runner.process_event(_event())

    assert runner._circuit_states["s1"] == "halted"
    assert strategy.enabled is False
    assert len(healthy.calls) == 2


@pytest.mark.asyncio
async def test_a_strategy_exception_without_an_exception_family_is_still_counted_as_a_failure(make_runner):
    runner, strategy = _registered(make_runner, metrics=_build_metrics(drop=("strategy_exceptions_total",)))
    runner.strategy_governor = _Governor()

    def explode(ctx, event):
        raise ValueError("bad")

    strategy.behaviour = explode

    await runner.process_event(_event())

    assert runner._failure_counts["s1"] == 1


@pytest.mark.asyncio
async def test_recovery_to_normal_survives_a_failing_circuit_gauge(make_runner):
    runner, strategy = _registered(make_runner)
    runner._circuit_states["s1"] = "degraded"
    runner._circuit_success_counts["s1"] = runner._circuit_recovery_threshold - 1
    runner._failure_counts["s1"] = 3
    runner.metrics.circuit_breaker_state.labels = MagicMock(side_effect=RuntimeError("gauge down"))

    await runner.process_event(_event())

    assert runner._circuit_states["s1"] == "normal"
    assert runner._failure_counts["s1"] == 0


@pytest.mark.asyncio
async def test_batched_metrics_are_published_every_nth_event_with_the_accumulated_totals(make_runner):
    runner, strategy = _registered(make_runner)
    runner._strategy_metrics_batch = 3
    answers = iter([[_new_order(intent_id=1)], [_new_order(intent_id=2)], []])
    strategy.behaviour = lambda ctx, event: next(answers)
    metrics = runner.test_metrics

    await runner.process_event(_event())
    await runner.process_event(_event())
    assert metrics.strategy_intents_total.child(strategy="s1").calls == []
    assert runner._strategy_pending_intents["s1"] == 2
    assert runner._strategy_pending_alpha_intent["s1"] == 2

    await runner.process_event(_event())

    assert metrics.strategy_intents_total.child(strategy="s1").calls == [("inc", 2)]
    assert metrics.alpha_signal_events_total.child(strategy="s1", outcome="intent").calls == [("inc", 2)]
    assert metrics.alpha_signal_events_total.child(strategy="s1", outcome="flat").calls == [("inc", 1)]
    assert runner._strategy_pending_intents["s1"] == 0
    assert runner._strategy_pending_alpha_intent["s1"] == 0
    assert runner._strategy_pending_alpha_flat["s1"] == 0


@pytest.mark.asyncio
async def test_batched_alpha_totals_stay_pending_when_the_alpha_families_are_absent(make_runner):
    metrics = _build_metrics(drop=("alpha_signal_events_total", "alpha_last_signal_ts"))
    runner, strategy = _registered(make_runner, metrics=metrics)
    runner._strategy_metrics_batch = 2
    answers = iter([[_new_order(intent_id=1)], []])
    strategy.behaviour = lambda ctx, event: next(answers)

    await runner.process_event(_event())
    await runner.process_event(_event())

    assert metrics.strategy_intents_total.child(strategy="s1").calls == [("inc", 1)]
    assert runner._strategy_pending_alpha_intent.get("s1", 0) == 0
    assert runner._strategy_pending_alpha_flat.get("s1", 0) == 0


def _typed_intent(symbol="TMFA6", length=17):
    frame = (
        "typed_intent_v1",
        1,
        "s1",
        symbol,
        int(IntentType.NEW),
        int(Side.BUY),
        170_000_000,
        1,
        int(TIF.LIMIT),
        "",
        0,
        0,
        "",
        "trace-1",
        "",
        0,
        0,
        "LMT",
    )
    return frame[:length]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("l1", "expected"),
    [
        ((0, 0, 0, 3_400_000_000, 0, 0, 0), 1_700_000_000),
        (None, 0),
        ((0, 0, 0, 0, 0, 0, 0), 0),
    ],
)
async def test_order_intents_are_stamped_with_the_book_mid_when_one_is_available(make_runner, l1, expected):
    runner, strategy = _registered(make_runner)
    runner._lob_l1_source = lambda symbol: l1
    intent = _new_order()
    strategy.behaviour = _returns(intent)

    await runner.process_event(_event())

    assert intent.decision_price == expected
    assert intent.decision_mid == expected
    assert runner.test_queue.put_nowait.call_args.args[0] is intent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intent", "expected_decision_price"),
    [
        (_typed_intent(), 1_700_000_000),
        (_typed_intent(length=16), 0),
        (_typed_intent(symbol=""), 0),
    ],
)
async def test_typed_intent_frames_are_stamped_only_when_complete_and_symbolised(
    make_runner, intent, expected_decision_price
):
    channel = _Channel()
    runner, strategy = _registered(make_runner, risk_queue=channel)
    runner._lob_l1_source = lambda symbol: (0, 0, 0, 3_400_000_000, 0, 0, 0)
    strategy.behaviour = _returns(intent)

    await runner.process_event(_event())

    (sent,) = channel.typed + channel.objects
    assert (sent[16] if len(sent) > 16 else 0) == expected_decision_price


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["missing", "fails"])
async def test_a_full_recorder_queue_never_blocks_the_intent_and_the_drop_counter_is_best_effort(make_runner, family):
    metrics = _build_metrics()
    if family == "missing":
        del metrics.recorder_intent_drop_total
    else:
        metrics.recorder_intent_drop_total = SimpleNamespace(inc=MagicMock(side_effect=RuntimeError("down")))
    recorder = asyncio.Queue(maxsize=1)
    recorder.put_nowait("occupied")
    runner, strategy = _registered(make_runner, metrics=metrics, recorder_queue=recorder)
    runner._intent_recorder_enabled = True
    strategy.behaviour = _returns(_new_order())

    await runner.process_event(_event())

    assert runner.test_queue.put_nowait.call_count == 1
    assert recorder.qsize() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", ["accepts", "missing", "raises"])
async def test_an_overflowing_rejection_sink_falls_back_to_telling_the_strategy_directly(make_runner, handler):
    queue = _queue_that_is_full()
    sink = asyncio.Queue(maxsize=1)
    sink.put_nowait("occupied")
    if handler == "missing":
        strategy = _Bare("s1", behaviour=_returns(_new_order(intent_id=9)))
    else:
        strategy = _Strategy("s1", behaviour=_returns(_new_order(intent_id=9)))
    runner, _ = _registered(make_runner, strategy=strategy, risk_queue=queue)
    runner._rejection_sink = sink
    if handler == "raises":
        strategy.on_risk_feedback = MagicMock(side_effect=RuntimeError("handler down"))

    await runner.process_event(_event())

    assert runner.test_metrics.rejection_sink_overflow_total.calls == [("inc", 1)]
    assert runner.test_metrics.intent_queue_full_total.calls == [("inc", 1)]
    if handler == "accepts":
        (feedback,) = strategy.feedback
        assert (feedback.intent_id, feedback.reason_code) == (9, "risk_queue_full_sink_overflow")
    if handler == "raises":
        strategy.on_risk_feedback.assert_called_once()


class _Track:
    def __init__(self, symbol_to_track):
        self.symbol_to_track = symbol_to_track


class _SessionStrategy:
    def __init__(self, strategy_id, symbols, on_session_end):
        self.strategy_id = strategy_id
        self.symbols = symbols
        self.enabled = True
        self.on_session_end = on_session_end

    def handle_event(self, ctx, event):
        return []


def _flatten_intent(strategy_id="s1", symbol="TMFA6", intent_id=5):
    return _intent(strategy_id=strategy_id, symbol=symbol, intent_id=intent_id, intent_type=IntentType.FORCE_FLAT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("track_gate", "track_name"),
    [
        (None, "day"),
        (_Track({"TMFA6": {"night"}}), "day"),
        (_Track({}), "day"),
    ],
)
async def test_force_flat_dispatch_does_nothing_without_a_track_gate_or_symbols_on_the_track(
    make_runner, track_gate, track_name
):
    runner = make_runner()
    hook = MagicMock(return_value=[_flatten_intent()])
    runner.register(_SessionStrategy("s1", {"TMFA6"}, hook))
    runner.track_gate = track_gate

    assert await runner.dispatch_session_end_force_flat(track_name) == 0

    hook.assert_not_called()


@pytest.mark.asyncio
async def test_force_flat_dispatch_submits_each_hook_intent_with_the_book_mid_and_residual_positions(make_runner):
    runner = make_runner(position_store=None)
    seen_positions = []

    def hook(ctx):
        seen_positions.append(dict(ctx.positions))
        return [_flatten_intent(intent_id=5), SimpleNamespace(symbol="", strategy_id="s1")]

    runner.register(_SessionStrategy("s1", {"TMFA6"}, hook))
    runner.register(_SessionStrategy("s2", {"TXFA6"}, MagicMock(return_value=[_flatten_intent("s2", "TXFA6", 6)])))
    runner.register(_Strategy("plain"))
    runner.register(_SessionStrategy("s3", set(), lambda ctx: None))
    runner.track_gate = _Track({"TMFA6": {"day"}, "TMFB6": {"night"}})
    runner._lob_l1_source = lambda symbol: (0, 0, 0, 3_400_000_000, 0, 0, 0)
    monkey_positions = {"s1": {"TMFA6": 3}}
    runner._build_positions_by_strategy = lambda: monkey_positions

    submitted = await runner.dispatch_session_end_force_flat("day")

    assert submitted == 2
    assert seen_positions == [{"TMFA6": 3}]
    sent = [call.args[0] for call in runner.test_queue.put_nowait.call_args_list]
    assert sent[0].intent_id == 5
    assert (sent[0].decision_price, sent[0].decision_mid) == (1_700_000_000, 1_700_000_000)
    assert sent[1].symbol == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("l1", [None, (0, 0, 0, 0, 0, 0, 0)])
async def test_force_flat_intents_are_still_sent_when_the_book_has_no_usable_mid(make_runner, l1):
    runner = make_runner()
    intent = _flatten_intent()
    runner.register(_SessionStrategy("s1", {"TMFA6"}, lambda ctx: [intent]))
    runner.track_gate = _Track({"TMFA6": {"day"}})
    runner._lob_l1_source = lambda symbol: l1

    assert await runner.dispatch_session_end_force_flat("day") == 1
    assert intent.decision_price == 0


@pytest.mark.asyncio
async def test_a_failing_hook_or_position_refresh_does_not_stop_the_other_strategies(make_runner):
    runner = make_runner()
    good = _flatten_intent("s2", "TMFA6", 8)

    def broken_hook(ctx):
        raise RuntimeError("hook bug")

    runner.register(_SessionStrategy("s1", {"TMFA6"}, broken_hook))
    runner.register(_SessionStrategy("s2", {"TMFA6"}, lambda ctx: [good]))
    runner.track_gate = _Track({"TMFA6": {"day"}})

    def refresh_fails():
        raise RuntimeError("store busy")

    runner._build_positions_by_strategy = refresh_fails

    assert await runner.dispatch_session_end_force_flat("day") == 1
    assert runner.test_queue.put_nowait.call_args.args[0] is good


@pytest.mark.asyncio
@pytest.mark.parametrize("sink", ["accepts", "full", "none"])
async def test_a_full_risk_queue_turns_a_force_flat_into_a_rejection_instead_of_a_submission(make_runner, sink):
    runner = make_runner(risk_queue=_queue_that_is_full())
    runner.register(_SessionStrategy("s1", {"TMFA6"}, lambda ctx: [_flatten_intent(intent_id=11)]))
    runner.track_gate = _Track({"TMFA6": {"day"}})
    rejections = asyncio.Queue(maxsize=1)
    if sink == "full":
        rejections.put_nowait("occupied")
    runner._rejection_sink = None if sink == "none" else rejections

    assert await runner.dispatch_session_end_force_flat("day") == 0

    if sink == "accepts":
        feedback = rejections.get_nowait()
        assert (feedback.intent_id, feedback.reason_code, feedback.side) == (
            11,
            "session_end_force_flat_queue_full",
            Side.BUY,
        )
    elif sink == "full":
        assert rejections.qsize() == 1
