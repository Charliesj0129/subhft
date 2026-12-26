"""Benchmarks of the paired performance gate.

Each factory builds its inputs once from the source tree the worker was started
on and returns run(k), which times k operations and returns nanoseconds. The
operations mirror tests/benchmark (the pytest cases, perf_regression_gate and
the micro benchmarks) and add the market-data, feature, risk and order kernels
of hft_platform.hotpath. Each factory fails when its operation did not reach the
path it names. Imports are local because they must resolve in the tree under
test.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import MagicMock, patch

import numpy as np

Run = Callable[[int], int]
CASES: dict[str, Callable[[], Run]] = {}


def case(name: str) -> Callable[[Callable[[], Run]], Callable[[], Run]]:
    def register(factory: Callable[[], Run]) -> Callable[[], Run]:
        CASES[name] = factory
        return factory

    return register


def _require(condition: object, what: str) -> None:
    if not condition:
        raise RuntimeError(f"benchmark did not reach the measured path: {what}")


def _calls(function: Callable[..., object], *args: object) -> Run:
    def run(k: int) -> int:
        start = perf_counter_ns()
        for _ in range(k):
            function(*args)
        return perf_counter_ns() - start

    return run


def _scratch() -> Path:
    return Path(tempfile.mkdtemp(prefix="unit10_paired_"))


@case("hotpath.scale_book_pair_stats")
def scale_book() -> Run:
    import test_hotpath_benchmark as bench

    return _calls(bench.python_scale_book_pair_stats)


@case("hotpath.normalize_bidask")
def normalize_book() -> Run:
    import test_hotpath_benchmark as bench

    return _calls(bench.python_normalize_bidask)


@case("hotpath.position_update")
def position_update() -> Run:
    import test_hotpath_benchmark as bench

    return _calls(bench._python_position_update)


def _fast_gate() -> object:
    from hft_platform.risk import fast_gate

    with patch.object(fast_gate, "KILL_SWITCH_SHM_NAME", f"bench_ks_{uuid.uuid4().hex[:8]}"):
        gate = fast_gate.FastGate(max_price=100000.0, max_qty=1000.0, create_shm=True)
    gate.unlink()
    return gate


def _gate_check(price: float, qty: float, expected: tuple[bool, int], killed: bool = False) -> Run:
    gate = _fast_gate()
    gate.set_kill_switch(killed)
    _require(gate.check(price, qty) == expected, "fast gate verdict")
    return _calls(gate.check, price, qty)


CASES["fast_gate.check_pass"] = partial(_gate_check, 500.0, 10.0, (True, 0))
CASES["fast_gate.check_reject_price"] = partial(_gate_check, 200000.0, 10.0, (False, 3))
CASES["fast_gate.check_reject_qty"] = partial(_gate_check, 500.0, 2000.0, (False, 4))
CASES["fast_gate.check_kill_switch"] = partial(_gate_check, 500.0, 10.0, (False, 1), True)


@case("fast_gate.check_order_numba_direct")
def check_order_direct() -> Run:
    from hft_platform.risk.fast_gate import _check_order

    flag = np.array([0], dtype=np.uint8)
    args = (500.0, 10.0, 100000.0, 1000.0, flag)
    _require(_check_order(*args) == (True, 0), "raw check")
    return _calls(_check_order, *args)


def _gate_batch(size: int) -> Run:
    gate = _fast_gate()

    def batch() -> None:
        for i in range(size):
            gate.check(500.0 + (i % 100), 10.0)

    return _calls(batch)


CASES["fast_gate.batch_100"] = partial(_gate_batch, 100)
CASES["fast_gate.batch_1000"] = partial(_gate_batch, 1000)


@case("gate.strategy_noop")
def strategy_noop() -> Run:
    import perf_regression_gate as gate

    loop = asyncio.new_event_loop()
    with patch("hft_platform.strategy.runner.StrategyRegistry") as registry:
        registry.return_value.instantiate.return_value = []
        runner = gate.StrategyRunner(MagicMock(), asyncio.Queue(), config_path="dummy")
    strategy = gate._NoopStrategy("noop", symbols=["2330"])
    runner.register(strategy)
    event = gate.TickEvent(
        meta=gate.MetaData(seq=1, topic="tick", source_ts=0, local_ts=0),
        symbol="2330",
        price=10000,
        volume=1,
        total_volume=1,
        bid_side_total_vol=0,
        ask_side_total_vol=0,
        is_simtrade=False,
        is_odd_lot=False,
    )

    def run(k: int) -> int:
        before = strategy.calls
        start = perf_counter_ns()
        loop.run_until_complete(gate._run_strategy_loop(runner, event, k))
        elapsed = perf_counter_ns() - start
        _require(strategy.calls - before == k, "strategy calls")
        return elapsed

    return run


def _risk(kind: str) -> Run:
    import perf_regression_gate as gate

    engine = gate._make_risk_engine_for_bench(str(_scratch()))
    intent = gate._make_risk_intent(price=1_000_000, qty=1)
    frame = gate._make_typed_frame(intent)
    if kind == "evaluate":
        _require(engine.evaluate(intent).approved, "approval")
        return _calls(engine.evaluate, intent)
    if kind == "typed":
        _require(engine.evaluate_typed_frame(frame).approved, "approval")
        return _calls(engine.evaluate_typed_frame, frame)
    view = engine.typed_frame_view(frame)
    if kind == "view":
        return _calls(engine.typed_frame_view, frame)
    create = engine.create_command_from_typed_frame
    _require(create(frame, intent_view=view) is not None, "command")
    return _calls(partial(create, frame, intent_view=view))


CASES["gate.risk_evaluate"] = partial(_risk, "evaluate")
CASES["gate.risk_evaluate_typed_frame"] = partial(_risk, "typed")
CASES["gate.risk_typed_frame_view"] = partial(_risk, "view")
CASES["gate.risk_create_command_from_typed"] = partial(_risk, "create")


def _risk_run(price: int) -> Run:
    import perf_regression_gate as gate

    loop = asyncio.new_event_loop()
    directory = str(_scratch())
    base = gate._make_risk_intent(price=price, qty=1)

    engine = gate._make_risk_engine_for_bench(directory)

    async def timed(k: int) -> int:
        engine.intent_queue, engine.order_queue = asyncio.Queue(), asyncio.Queue()
        engine.running = True
        intents = [replace(base, intent_id=base.intent_id + i) for i in range(k)]
        task = asyncio.create_task(engine.run())
        await asyncio.sleep(0)
        start = perf_counter_ns()
        for intent in intents:
            engine.intent_queue.put_nowait(intent)
        await engine.intent_queue.join()
        elapsed = perf_counter_ns() - start
        _require(engine.order_queue.qsize() == (k if price else 0), "risk run verdicts")
        engine.running = False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return elapsed

    def run(k: int) -> int:
        with patch("hft_platform.risk.engine.logger"):
            return loop.run_until_complete(timed(k))

    return run


CASES["gate.risk_run_approve"] = partial(_risk_run, 1_000_000)
CASES["gate.risk_run_reject"] = partial(_risk_run, 0)


def _gateway(kind: str) -> Run:
    import perf_regression_gate as gate

    loop = asyncio.new_event_loop()
    directory = str(_scratch())
    base = gate._make_risk_intent(price=1_000_000, qty=1)

    risk_engine = gate._make_risk_engine_for_bench(directory)

    async def timed(k: int) -> int:
        adapter = gate._NoopOrderAdapter()
        with patch.dict(os.environ, {"HFT_GATEWAY_STARTUP_HOLDOFF_S": "0"}):
            policy = gate.GatewayPolicy()
        with patch.dict(os.environ, {"HFT_EXPOSURE_MAX_ORDERS": str(k)}):
            exposure = gate.ExposureStore()
        service = gate.GatewayService(
            channel=gate.LocalIntentChannel(maxsize=1024, ttl_ms=0),
            risk_engine=risk_engine,
            order_adapter=adapter,
            exposure_store=exposure,
            dedup_store=gate.IdempotencyStore(persist_enabled=False),
            storm_guard=gate._StormGuardStub(),
            policy=policy,
        )
        if kind == "typed":
            envelopes = [
                gate.TypedIntentEnvelope(
                    payload=gate._make_typed_frame(replace(base, intent_id=i + 1)), enqueued_ns=0, ack_token=str(i)
                )
                for i in range(k)
            ]
        else:
            envelopes = [
                gate.IntentEnvelope(intent=replace(base, intent_id=i + 1), enqueued_ns=0, ack_token=str(i))
                for i in range(k)
            ]
        start = perf_counter_ns()
        for envelope in envelopes:
            await service._process_envelope(envelope)
        elapsed = perf_counter_ns() - start
        _require(adapter.dispatched == k, "gateway dispatch")
        return elapsed

    return lambda k: loop.run_until_complete(timed(k))


CASES["gate.gateway_process_envelope_obj"] = partial(_gateway, "obj")
CASES["gate.gateway_process_envelope_typed"] = partial(_gateway, "typed")


@case("gate.research_backtest")
def research_backtest() -> Run:
    """One operation is a scorecard run over 4,000 rows with the adapter replaced, as in perf_regression_gate."""
    import perf_regression_gate as gate

    import research.backtest.hft_native_runner as runner_module

    rows = 4_000
    rng = np.random.default_rng(7)
    names = ("bid_px", "ask_px", "bid_qty", "ask_qty", "volume")
    array = np.zeros(rows, dtype=[(name, "f8") for name in names])
    mid = 100 + np.cumsum(rng.normal(0, 0.02, size=rows))
    array["bid_px"] = mid - 0.05
    array["ask_px"] = mid + 0.05
    for name, low, high in (("bid_qty", 1, 50), ("ask_qty", 1, 50), ("volume", 0, 10)):
        array[name] = rng.integers(low, high, size=rows).astype(np.float64)
    equity = np.linspace(1_000_000, 1_010_000, rows, dtype=np.float64)
    signal = rng.uniform(-1, 1, size=rows)
    position = np.zeros(rows, dtype=np.float64)
    directory = _scratch()
    path = str(directory / "research.npy")
    np.save(path, array)
    with np.load(runner_module.ensure_hftbt_npz(path), allow_pickle=False) as data:
        split = np.asarray(data["data"])
    cut = int(len(split) * 0.7)
    head, tail = str(directory / "is.npz"), str(directory / "oos.npz")
    np.savez(head, data=split[:cut])
    np.savez(tail, data=split[cut:])
    runner = gate.HftNativeRunner(gate._DummyAlpha(), gate.BacktestConfig(data_paths=[path]))
    patches = (
        patch.object(runner_module, "_run_adapter_slice", new=lambda *a, **kw: (equity, signal, mid, position)),
        patch.object(runner_module, "_split_npz", new=lambda *a, **kw: (head, tail)),
    )
    for replacement in patches:
        replacement.start()
    return _calls(runner.run)


@case("gate.research_search")
def research_search() -> Run:
    """One operation is a two-trial random search with the same seed."""
    import perf_regression_gate as gate

    rng = np.random.default_rng(123)
    n = 10_000
    features = {f"f{i}": rng.normal(size=n) for i in range(16)}
    returns = rng.normal(scale=0.001, size=n)
    pool = {f"p{i}": rng.normal(size=n) for i in range(16)}

    def search() -> None:
        gate.AlphaSearchEngine(features=features, returns=returns, pool_signals=pool, random_seed=7).random_search(
            n_trials=2
        )

    return _calls(search)


def _reset_registry(module: object) -> None:
    with module.CLIENT_REGISTRY_LOCK:
        module.CLIENT_REGISTRY.clear()
        module.CLIENT_REGISTRY_BY_CODE.clear()
        module.CLIENT_REGISTRY_SNAPSHOT = ()
        module.CLIENT_REGISTRY_BY_CODE_SNAPSHOT = {}
        for name, empty in (
            ("CLIENT_REGISTRY_WILDCARD_SNAPSHOT", ()),
            ("CLIENT_DISPATCH_SNAPSHOT", ()),
            ("CLIENT_DISPATCH_BY_CODE_SNAPSHOT", {}),
            ("CLIENT_DISPATCH_WILDCARD_SNAPSHOT", ()),
        ):
            if hasattr(module, name):
                setattr(module, name, empty)
        module.TOPIC_CODE_CACHE.clear()


def _dispatch(miss_every: int) -> Run:
    """Routed callback dispatch over 64 clients; with miss_every, the soak mix of unroutable events."""
    import perf_regression_gate as gate

    module = gate.shio_mod
    clients = [gate._RouteClient(str(2300 + i)) for i in range(64)]
    wildcard = gate._RouteClient("wild")
    wildcard.allow_symbol_fallback = True
    target = clients[32].code
    good = (f"Q/TSE/{target}", type("Quote", (), {"code": target})())
    bad = ("UNPARSEABLE@@@", object())

    def register() -> None:
        _reset_registry(module)
        for client in clients:
            module._registry_register(client)
            module._registry_rebind_codes(client, [client.code])
        if miss_every:
            module._registry_register(wildcard)

    def run(k: int) -> int:
        register()
        module.dispatch_tick_cb(*good)
        before = clients[32].count
        with patch.multiple(module, _ROUTE_MISS_LOG_EVERY=10_000_000, _ROUTE_MISS_STRICT=False, create=True):
            start = perf_counter_ns()
            for i in range(k):
                module.dispatch_tick_cb(*(bad if miss_every and i % miss_every == 0 else good))
            elapsed = perf_counter_ns() - start
        expected = k - ((k + miss_every - 1) // miss_every if miss_every else 0)
        _require(clients[32].count - before == expected, "callback routing")
        return elapsed

    return run


CASES["gate.shioaji_callback_dispatch"] = partial(_dispatch, 0)
CASES["gate.shioaji_callback_soak"] = partial(_dispatch, 50)


@case("gate.market_data_callback_parse")
def callback_parse() -> Run:
    import perf_regression_gate as gate

    client = MagicMock(spec=gate.ShioajiClient)
    client.symbols = [{"code": "2330", "exchange": "TSE", "price_scale": 1}]
    service = gate.MarketDataService(gate.RingBufferBus(size=1024), asyncio.Queue(maxsize=1024), client)
    service.loop = gate._DummyLoop()
    service._raw_first_seen = True
    service._raw_first_parsed = True
    payload = {
        "code": "2330",
        "ts": 1,
        "bid_price": [100.0],
        "bid_volume": [1],
        "ask_price": [100.1],
        "ask_volume": [1],
    }
    service._on_shioaji_event("TSE", payload)
    _require(service.loop.count > 0, "callback handoff")
    return _calls(service._on_shioaji_event, "TSE", payload)


@case("gate.feature_engine_lob_stats")
def feature_stats() -> Run:
    import perf_regression_gate as gate

    _, stats = gate._feature_bench_event_stats(1, 1_000_000, 10, 1_001_000, 12)

    def run(k: int) -> int:
        engine = gate.FeatureEngine(emit_events=True)
        start = perf_counter_ns()
        for i in range(k):
            engine.process_lob_stats(replace(stats, ts=i + 1), local_ts_ns=i + 1)
        return perf_counter_ns() - start

    return run


@case("gate.feature_engine_lob_update")
def feature_lob_update() -> Run:
    import perf_regression_gate as gate

    events = [
        gate._feature_bench_event_stats(
            i + 1, 1_000_000 + 100 * (i // 3), 10 + i % 4, 1_001_000 + 100 * (i // 5), 12 + i % 3
        )
        for i in range(32)
    ]

    def run(k: int) -> int:
        engine = gate.FeatureEngine(emit_events=True)
        start = perf_counter_ns()
        for i in range(k):
            event, stats = events[i % 32]
            ts = i + 1
            meta = replace(event.meta, seq=ts, source_ts=ts, local_ts=ts)
            engine.process_lob_update(replace(event, meta=meta), replace(stats, ts=ts), local_ts_ns=ts)
        return perf_counter_ns() - start

    return run


@case("gate.recorder_batcher_add")
def batcher_add() -> Run:
    import perf_regression_gate as gate

    loop = asyncio.new_event_loop()

    def run(k: int) -> int:
        start = perf_counter_ns()
        loop.run_until_complete(gate._run_recorder_batcher_add(k))
        return perf_counter_ns() - start

    return run


def _map_record(kind: str) -> Run:
    import perf_regression_gate as gate

    metadata, codec = gate._recorder_bench_metadata()
    meta = gate.MetaData(seq=1, topic=kind, source_ts=1, local_ts=1)
    if kind == "tick":
        event = gate.TickEvent(
            meta=meta,
            symbol="2330",
            price=10000,
            volume=1,
            total_volume=1,
            bid_side_total_vol=0,
            ask_side_total_vol=0,
            is_simtrade=False,
            is_odd_lot=False,
        )
    else:
        event = gate.BidAskEvent(
            meta=meta,
            symbol="2330",
            bids=[[10000 - 10 * i, 10 * (i + 1)] for i in range(5)],
            asks=[[10010 + 10 * i, 10 * (i + 1)] for i in range(5)],
            is_snapshot=False,
        )
    _require(gate.map_event_to_record(event, metadata, codec), "record")
    return _calls(gate.map_event_to_record, event, metadata, codec)


CASES["gate.recorder_map_tick"] = partial(_map_record, "tick")
CASES["gate.recorder_map_bidask"] = partial(_map_record, "bidask")


def _backtest_adapter(kind: str) -> Run:
    import micro_bench_backtest as bench

    module = bench.hbt_adapter
    for name, value in (
        ("HFTBACKTEST_AVAILABLE", True),
        ("HashMapMarketDepthBacktest", bench._Hbt),
        ("BacktestAsset", bench._BacktestAsset),
        ("IOC", object()),
        ("GTC", object()),
        ("LIMIT", object()),
        ("_detect_wait_status_mode", lambda: "modern"),
    ):
        setattr(module, name, value)

    def build() -> object:
        return module.HftBacktestAdapter(
            strategy=bench._NoopStrategy("t"), asset_symbol="X", data="d", equity_sample_ns=1
        )

    if kind == "stats":
        adapter = build()
        adapter._total_buy_fills = adapter._total_sell_fills = 5_000
        for i in range(10_000):
            adapter._record_fill(i * 1_000_000, 1 if i % 2 == 0 else -1, i, 20000 + i * 10)
        _require(adapter.fill_stats["n_fill_events"] == 10_000, "fill log")
        return _calls(lambda: adapter.fill_stats)

    def run(k: int) -> int:
        adapter = build()
        adapter._reset_equity_buffers()
        if kind == "fill":
            start = perf_counter_ns()
            for i in range(k):
                adapter._record_fill(i * 1000, 1, i + 1, 20000 + i)
        else:
            start = perf_counter_ns()
            for i in range(k):
                adapter._maybe_record_equity_point(i, 10000, 10010)
        return perf_counter_ns() - start

    return run


CASES["backtest.fill_recording"] = partial(_backtest_adapter, "fill")
CASES["backtest.equity_sampling"] = partial(_backtest_adapter, "equity")
CASES["backtest.fill_stats"] = partial(_backtest_adapter, "stats")


def _normalize_payload(kind: str, decimal_prices: bool) -> Run:
    import bench_shioaji_normalize_decimal as bench

    normalizer, path = bench._make_normalizer()
    Path(path).unlink()
    convert = bench._as_decimal if decimal_prices else float
    if kind == "tick":
        payload = bench._tick_payload(convert(580.0), 1)
        function = normalizer.normalize_tick
    else:
        payload = bench._bidask_payload([convert(p) for p in bench._PRICES], 1)
        function = normalizer.normalize_bidask
    _require(function(payload) is not None, "normalized event")
    return _calls(function, payload)


for _kind in ("tick", "bidask"):
    for _type in ("float", "decimal"):
        CASES[f"normalizer.{_kind}_{_type}"] = partial(_normalize_payload, _kind, _type == "decimal")


def _exposure(mode: str) -> Run:
    import micro_bench_pending_exposure as bench

    book = bench.prepared(order_capacity=512, alias_capacity=512, deal_capacity=512)
    for _ in range(512):
        bench.cycle(book, mode)

    def run(k: int) -> int:
        start = perf_counter_ns()
        for _ in range(k):
            bench.cycle(book, mode)
        return perf_counter_ns() - start

    return run


for _mode in ("reserve", "cancel", "fill"):
    CASES[f"pending_exposure.{_mode}"] = partial(_exposure, _mode)


@case("lob.process_event")
def lob_engine_event() -> Run:
    from hft_platform.events import BidAskEvent, MetaData
    from hft_platform.feed_adapter.lob_engine import LOBEngine

    events = [
        BidAskEvent(
            meta=MetaData(seq=i + 1, topic="bidask", source_ts=i + 1, local_ts=i + 1),
            symbol="2330",
            bids=np.array([[1_000_000 - 100 * d - 100 * (i % 3), 10 + d + i % 7] for d in range(5)], dtype=np.int64),
            asks=np.array([[1_000_100 + 100 * d + 100 * (i % 5), 11 + d + i % 4] for d in range(5)], dtype=np.int64),
            is_snapshot=False,
        )
        for i in range(32)
    ]
    engine = LOBEngine()
    _require(engine.process_event(events[0]) is not None, "book statistics")

    def run(k: int) -> int:
        start = perf_counter_ns()
        for i in range(k):
            engine.process_event(events[i % 32])
        return perf_counter_ns() - start

    return run


def _event_rows() -> np.ndarray:
    from hft_platform.hotpath import layout as L

    rows = np.zeros((256, L.EVENT_WIDTH), dtype=np.int64)
    rng = np.random.default_rng(11)
    for row in rows:
        row[L.EV_KIND] = L.KIND_BIDASK
        row[L.EV_EXCH_TS] = 0
        row[L.EV_N_BID] = row[L.EV_N_ASK] = L.MAX_LEVELS
        best = 1_000_000 + 100 * int(rng.integers(-3, 4))
        for level in range(L.MAX_LEVELS):
            row[L.EV_BID_PX + level] = best - 100 * level
            row[L.EV_ASK_PX + level] = best + 100 * (level + 1)
            row[L.EV_BID_QTY + level] = int(rng.integers(1, 50))
            row[L.EV_ASK_QTY + level] = int(rng.integers(1, 50))
    return rows


@case("kernel.lob_apply")
def lob_kernel() -> Run:
    from numba import njit

    from hft_platform.hotpath.lob import lob_apply_one, new_books

    @njit
    def drive(books, imbalance, rows, k):
        total = 0
        for i in range(k):
            total += lob_apply_one(books, imbalance, rows[i & 255])
        return total

    books, imbalance = new_books(1)
    rows = _event_rows()
    _require(drive(books, imbalance, rows, 256) > 0, "book kernel")
    return _calls_once(partial(drive, books, imbalance, rows))


def _calls_once(kernel: Callable[[int], object]) -> Run:
    """Time one compiled call that loops k times itself."""

    def run(k: int) -> int:
        start = perf_counter_ns()
        kernel(k)
        return perf_counter_ns() - start

    return run


@case("kernel.feature_process")
def feature_kernel() -> Run:
    from numba import njit

    from hft_platform.feature.engine import FeatureEngine
    from hft_platform.hotpath import features as F
    from hft_platform.hotpath.lob import lob_apply_one, new_books

    spec = FeatureEngine(kernel_backend="python")._feature_set
    warmup = np.array([item.warmup_min_events for item in spec.features], dtype=np.int64)

    @njit
    def drive(states, books, imbalance, rows, warm, k):
        done = 0
        for i in range(k):
            row = rows[i & 255]
            lob_apply_one(books, imbalance, row)
            done += F.feature_process(states, books, row, 0, F.N_V3, 2.0 / 9.0, True, warm) == F.FEAT_OK
        return done

    books, imbalance = new_books(1)
    states = F.new_states(1)
    rows = _event_rows()
    _require(drive(states, books, imbalance, rows, warmup, 256) == 256, "feature kernel")
    return _calls_once(partial(drive, states, books, imbalance, rows, warmup))


@case("kernel.risk_decide_new")
def risk_kernel() -> Run:
    from numba import njit

    from hft_platform.hotpath import risk as R
    from hft_platform.hotpath.layout import SIDE_BUY

    wall, mono, big = 1_800_000_000_000_000_000, 1_000_000_000_000, 10**12
    ctl, rk = R.new_control(1)
    for index, value in (
        (R.K_TRADING_ENABLED, 1),
        (R.K_MAX_LOTS, 10**9),
        (R.K_DL_OPEN_OK, 1),
        (R.K_DL_VALID_UNTIL, 2**62),
        (R.K_DL_BOUNDARY, 2**62),
        (R.K_PUBLISH_MONO, mono),
        (R.K_PUBLISH_MAX_AGE, 2**62),
    ):
        ctl[index] = value
    R.rk_write_row(rk, 0, big, big, big, 1, 2**62, 2**62)

    @njit
    def drive(ctl, rk, k):
        approved = 0
        for i in range(k):
            code, _, _ = R.risk_decide_new(ctl, rk, 0, SIDE_BUY, 1000 + (i & 7), 1, wall, mono, 0, 0)
            approved += code == R.R_OK
        return approved

    _require(drive(ctl, rk, 64) == 64, "risk kernel approval")
    return _calls_once(partial(drive, ctl, rk))


@case("kernel.order_gate_admit_release")
def order_gate_kernel() -> Run:
    """One operation is one admission with its command write, followed by the terminal release."""
    from numba import njit

    from hft_platform.hotpath import order_gate as G
    from hft_platform.hotpath.layout import CMD_WIDTH, SIDE_BUY
    from hft_platform.hotpath.ring import CURSOR_WORDS, HEAD, TAIL

    wm, tab, st = G.new_gate_state(1, 64)
    cmds = np.zeros((64, CMD_WIDTH), dtype=np.int64)
    cursors = np.zeros(CURSOR_WORDS, dtype=np.int64)
    globals_ = np.zeros(256, dtype=np.int64)

    @njit
    def drive(wm, tab, st, cmds, cursors, globals_, first, k):
        admitted = 0
        for i in range(k):
            intent = first + i
            admitted += (
                G.admit_new(
                    wm, tab, st, 0, intent, False, True, 0, SIDE_BUY, 1000, 1, 1, 10**12, 1, cmds, cursors, globals_
                )
                == G.ADMITTED
            )
            G.release_terminal(tab, st, 0, intent)
            cursors[TAIL] = cursors[HEAD]
        return admitted

    issued = [1]

    def kernel(k: int) -> None:
        admitted = drive(wm, tab, st, cmds, cursors, globals_, issued[0], k)
        issued[0] += k
        _require(admitted == k, "admission")

    kernel(64)
    return _calls_once(kernel)


@case("kernel.ledger_admit_reject_unsent")
def ledger_kernel() -> Run:
    """One operation reserves one lot and releases it as never sent."""
    from numba import njit

    from hft_platform.hotpath import ledger as G
    from hft_platform.hotpath.layout import SIDE_BUY

    book = G.new_ledger(1, 1, 256, 256, 256, 256)
    G.ledger_set_strategy_position(book, 0, 0, 0)
    G.ledger_set_position(book, 0, 0, 0)

    @njit
    def drive(book, k):
        done = 0
        for _ in range(k):
            if G.ledger_admit(book, 0, 0, SIDE_BUY, 1, 10**9, 10**9, 0) == G.L_OK:
                done += G.ledger_reject_unsent(book, 0, 0, SIDE_BUY, book[G.H_LAST_ID]) == G.L_OK
        return done

    def kernel(k: int) -> None:
        _require(drive(book, k) == k, "ledger cycle")

    kernel(512)
    return _calls_once(kernel)


@case("kernel.md_normalize_row")
def normalize_kernel() -> Run:
    from numba import njit

    from hft_platform.hotpath import layout as L
    from hft_platform.hotpath import md_normalize as N

    events = _event_rows()
    rows = np.zeros((256, N.RAW_WIDTH), dtype=np.int64)
    real = rows.view(np.float64)
    rows[:, N.RAW_KIND] = L.KIND_BIDASK
    rows[:, N.RAW_N_BID] = rows[:, N.RAW_N_ASK] = L.MAX_LEVELS
    for price, quantity, source_price, source_quantity in (
        (N.RAW_BID_PX, N.RAW_BID_QTY, L.EV_BID_PX, L.EV_BID_QTY),
        (N.RAW_ASK_PX, N.RAW_ASK_QTY, L.EV_ASK_PX, L.EV_ASK_QTY),
    ):
        real[:, price : price + L.MAX_LEVELS] = events[:, source_price : source_price + L.MAX_LEVELS] / 10_000.0
        rows[:, quantity : quantity + L.MAX_LEVELS] = events[:, source_quantity : source_quantity + L.MAX_LEVELS]
    scales = np.array([10_000], dtype=np.int64)

    @njit
    def drive(rows, scales, k):
        out = np.zeros(L.EVENT_WIDTH, dtype=np.int64)
        accepted = 0
        for i in range(k):
            accepted += N.normalize_row(rows[i & 255], scales, 0, 0, out) == N.NORM_OK
        return accepted

    _require(drive(rows, scales, 256) == 256, "normalization")
    return _calls_once(partial(drive, rows, scales))
