"""Cost of recording metrics, as a share of the real per-event and per-order service cost.

Market data: the whole engine-side path of one broker callback, from
``MarketDataService._on_shioaji_event`` through the queue, normalization, book,
features, the recorder mapping, bus publish and Redis payload build. The workload
and the stubbed sinks are those of ``scripts/latency/md_ab_bench.py``.

Order: strategy event, intent, gateway, risk, order adapter with a broker double,
one broker order-status callback, one deal and the position update. The broker's
own latency is not in the denominator, which makes the ratio larger, not smaller.

Two independent numerators, both over the same denominator (thread CPU per event
with recording on, less the measured cost of this script's own timers):

``replay``   every metric write is captured with its call site and arguments. Each
             site is then replayed at full length. The cost of a write includes
             ``labels()``, ``LatencyRecorder.record`` and, for buffered
             histograms, the later folding. Caches are warm, so this is a floor.
``in_situ``  recording is replaced by empty calls in every second batch. The
             difference between paired batches, plus the cost of the empty calls,
             is the overhead inside the real path, with its standard error.

Guards at the call sites, such as sampling counters and ``if metrics``, are in
neither numerator. Folding is only in ``replay``.

``--mode original`` uses prometheus_client's classes and ``--mode buffered`` sets
``HFT_METRICS_BUFFERED=1``. The run fails if a counter or histogram does not equal
the number of events or orders processed.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "latency"))

BATCH = 250
TARGET_PCT = 0.1
WRITES = {"counter": ("inc",), "gauge": ("set", "inc", "dec"), "histogram": ("observe",)}


def percentiles(values: np.ndarray) -> dict[str, float]:
    points = np.percentile(values, [50, 99, 99.9, 99.99])
    return {name: round(float(v), 1) for name, v in zip(("p50", "p99", "p99_9", "p99_99"), points, strict=True)}


def timer_overhead(samples: int = 1_000_000) -> dict[str, float]:
    clock, out = time.perf_counter_ns, []
    keep = out.append
    for _ in range(samples):
        start = clock()
        keep(clock() - start)
    return percentiles(np.asarray(out)) | {"n": samples, "mean": round(float(np.mean(out)), 1)}


class Capture:
    """Record each metric write made by the platform, by call site, while ``active``."""

    def __init__(self) -> None:
        self.active = False
        self.sites: dict[tuple[str, ...], list[Any]] = defaultdict(list)
        self.targets: dict[tuple[str, ...], tuple[str, Any, Any]] = {}
        self._undo: list[tuple[Any, str, Any]] = []
        self._depth = 0

    def install(self) -> None:
        from prometheus_client import metrics as client

        from hft_platform.observability import buffered_metrics
        from hft_platform.observability.latency import LatencyRecorder

        for cls in (client.Counter, client.Gauge, client.Histogram):
            for name in WRITES[cls._type]:
                self._wrap(cls, name)
        self._wrap(client.MetricWrapperBase, "labels")
        self._wrap(buffered_metrics.BufferedCounter, "inc")
        self._wrap(buffered_metrics._FastLabels, "labels")
        self._wrap(LatencyRecorder, "record")
        for collector in list(client.REGISTRY._collector_to_names):
            if not isinstance(collector, client.MetricWrapperBase):
                continue
            for metric in (collector, *(getattr(collector, "_metrics", None) or {}).values()):
                for name in ("inc", "set", "observe", "labels"):
                    if name in getattr(metric, "__dict__", {}):
                        self._wrap(metric, name)

    def remove(self) -> None:
        for cls, name, original in reversed(self._undo):
            setattr(cls, name, original)
        self._undo.clear()

    def _wrap(self, owner: Any, name: str) -> None:
        """Wrap a method of a class, or the C callable a buffered metric carries on the instance."""
        original = owner.__dict__[name]
        self._undo.append((owner, name, original))
        capture = self
        bound = not isinstance(owner, type)

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            if not capture.active or capture._depth:
                return original(*args, **kwargs)
            capture._depth += 1
            try:
                return original(*args, **kwargs)
            finally:
                target, args = (owner, args) if bound else (args[0], args[1:])
                capture._depth -= 1
                frame = sys._getframe(1)
                module = frame.f_code.co_filename.rsplit("hft_platform/", 1)[-1]
                labels = tuple(getattr(target, "_labelvalues", ()))
                metric = getattr(target, "_name", "LatencyRecorder")
                stage = (str(args[0]),) if name == "record" else ()
                key = (metric, *labels, *stage, name, f"{module}:{frame.f_lineno}")
                capture.sites[key].append((args, kwargs))
                capture.targets[key] = (name, target, None)

        setattr(owner, name, wrapped)


def noop(*args: Any, **kwargs: Any) -> None:
    return None


class Mute:
    """Replace the captured write methods by empty calls on the very objects the platform holds, and put them back."""

    def __init__(self, capture: Capture) -> None:
        self._swaps: dict[tuple[int, str], tuple[Any, str, Any, Any]] = {}
        for name, target, _ in capture.targets.values():
            if name != "labels":
                self._add(target, name, noop)
        silent = SimpleNamespace(inc=noop, set=noop, observe=noop, dec=noop)
        for name, target, _ in capture.targets.values():
            if name == "labels":
                self._add(target, name, lambda *args, **kwargs: silent)

    def _add(self, target: Any, name: str, replacement: Any) -> None:
        self._swaps[id(target), name] = (target, name, target.__dict__.get(name), replacement)

    def on(self) -> None:
        for target, name, _, replacement in self._swaps.values():
            setattr(target, name, replacement)

    def off(self) -> None:
        for target, name, original, _ in self._swaps.values():
            if original is None:
                target.__dict__.pop(name, None)
            else:
                setattr(target, name, original)


def _loop_ns(body: Any, calls: list[Any], repeats: int) -> float:
    best = []
    for _ in range(3):
        start = time.perf_counter_ns()
        for _ in range(repeats):
            body(calls)
        best.append((time.perf_counter_ns() - start) / (repeats * len(calls)))
    return float(np.median(best))


def _write_topic(bound: Any, items: list[Any]) -> None:
    for value in items:
        bound.labels(topic=value)


def _write_unit(bound: Any, drain: Any, items: list[Any]) -> None:
    for _value in items:
        bound.inc()
    drain()


def _write_amount(bound: Any, drain: Any, items: list[Any]) -> None:
    for value in items:
        bound.inc(value)
    drain()


def _write_set(bound: Any, drain: Any, items: list[Any]) -> None:
    for value in items:
        bound.set(value)
    drain()


def _write_observe(bound: Any, drain: Any, items: list[Any]) -> None:
    for value in items:
        bound.observe(value)
    drain()


WRITERS = {
    ("inc", False): _write_unit,
    ("inc", True): _write_amount,
    ("set", True): _write_set,
    ("observe", True): _write_observe,
}


def replay(capture: Capture, units: int, total: int) -> tuple[list[dict[str, Any]], float]:
    """Time each site on its own captured arguments; ``total`` writes per site at least."""
    from hft_platform.observability.buffered_metrics import _DRAIN

    rows = []
    for key, calls in capture.sites.items():
        name, target, _ = capture.targets[key]
        keywords = calls[0][1]
        if name == "record":
            values = [(args[1], kw.get("trace_id", ""), kw.get("symbol", "")) for args, kw in calls]

            def write(items: list[Any], bound: Any = target, stage: str = calls[0][0][0]) -> None:
                for value, trace_id, symbol in items:
                    bound.record(stage, value, trace_id=trace_id, symbol=symbol)
                _DRAIN.drain()

            def empty(items: list[Any]) -> None:
                for _value, _trace_id, _symbol in items:
                    pass

        elif name == "labels" and set(keywords) == {"topic"}:
            values = [kw["topic"] for _, kw in calls]
            write = partial(_write_topic, target)

            def empty(items: list[Any]) -> None:
                for _value in items:
                    pass

        elif name == "labels":
            values = [kw for _, kw in calls]

            def write(items: list[Any], bound: Any = target) -> None:
                for value in items:
                    bound.labels(**value)

            def empty(items: list[Any]) -> None:
                for _value in items:
                    pass

        else:
            values = [args[0] if args else None for args, _ in calls]
            write = partial(WRITERS[name, bool(calls[0][0])], target, _DRAIN.drain)

            def empty(items: list[Any]) -> None:
                for _value in items:
                    pass

        stretched = (values * (8192 // len(values) + 1))[:8192]
        repeats = max(1, math.ceil(total / 3 / len(stretched)))
        cost = max(0.0, _loop_ns(write, stretched, repeats) - _loop_ns(empty, stretched, repeats))
        per_unit = len(calls) / units
        rows.append(
            {
                "site": " ".join(key),
                "writes_per_unit": round(per_unit, 4),
                "ns_per_write": round(cost, 1),
                "ns_per_unit": round(cost * per_unit, 2),
                "timed_writes": 3 * repeats * len(stretched),
            }
        )
    rows.sort(key=lambda row: -row["ns_per_unit"])
    return rows, sum(row["ns_per_unit"] for row in rows)


def empty_call_ns(capture: Capture, units: int) -> float:
    """What the muted batches still pay: one empty call for each write."""
    calls = sum(len(c) for c in capture.sites.values()) / units
    start = time.perf_counter_ns()
    for _ in range(1_000_000):
        noop(1)
    called = time.perf_counter_ns() - start
    start = time.perf_counter_ns()
    for _ in range(1_000_000):
        pass
    return calls * (called - (time.perf_counter_ns() - start)) / 1e6


def summarize(
    capture: Capture, units: int, real: list[float], muted: list[float], timer_ns: float, replay_total: int
) -> dict[str, Any]:
    """``real`` and ``muted`` are CPU ns per event or order of paired batches."""
    rows, replayed = replay(capture, units, replay_total)
    service = float(np.mean(real)) - timer_ns
    difference = np.asarray(real) - np.asarray(muted)
    in_situ = float(difference.mean()) + empty_call_ns(capture, units)
    return {
        "denominator_service_cpu_ns": round(service, 1),
        "replay_ns": round(replayed, 1),
        "replay_pct": round(100 * replayed / service, 4),
        "in_situ_ns": round(in_situ, 1),
        "in_situ_se_ns": round(float(difference.std(ddof=1)) / math.sqrt(len(difference)), 1),
        "in_situ_pct": round(100 * in_situ / service, 4),
        "in_situ_batches": len(difference),
        "budget_ns_at_target": round(service * TARGET_PCT / 100, 1),
        "writes_per_unit": round(sum(len(c) for c in capture.sites.values()) / units, 3),
        "sites": rows,
    }


async def market_data(events: int, captured: int, replay_total: int) -> dict[str, Any]:
    import md_ab_bench as bench

    plan = bench.build_plan(bench.WorkloadSpec(), min(events, 200_000), 1.0, bench.DEFAULT_WARMUP_PER_SYMBOL)
    svc, _, _ = bench._build_service(0, bench.DEFAULT_QUEUE_SIZE, plan)

    async def connected() -> None:
        return None

    svc._connect_sequence = connected
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0.05)
    clock = time.perf_counter_ns
    service_ns: list[int] = []
    process_raw = svc._process_raw

    def timed(raw: Any) -> None:
        start = clock()
        process_raw(raw)
        service_ns.append(clock() - start)

    async def offer(payloads: list[dict[str, Any]]) -> float:
        now = time.time_ns()
        stamped = [{**payload, "ts": now} for payload in payloads]
        gc.collect(0)
        start = time.thread_time_ns()
        for payload in stamped:
            svc._on_shioaji_event(bench.EXCHANGE, payload)
        while svc.raw_queue.empty():
            await asyncio.sleep(0)
        await svc.raw_queue.join()
        return (time.thread_time_ns() - start) / len(stamped)

    async def cycle(offset: int) -> float:
        start = offset * BATCH % (len(plan.events) - BATCH + 1)
        return await offer(plan.events[start : start + BATCH])

    for start in range(0, len(plan.warmup), BATCH):
        await offer(plan.warmup[start : start + BATCH])
    for step in range(40):
        await cycle(step)
    capture = Capture()
    capture.install()
    capture.active = True
    for step in range(captured // BATCH):
        await cycle(step)
    capture.active = False
    capture.remove()
    units = captured // BATCH * BATCH
    children = [svc.metrics_registry.feed_events_total.labels(type=kind) for kind in ("tick", "bidask")]
    lob_only = svc.metrics_registry.lob_only_latency_ns
    before = sum(child._value.get() for child in children)
    observed_before = sum(bucket.get() for bucket in lob_only._buckets)
    phase = svc._md_latency_counter
    mute = Mute(capture)
    real: list[float] = []
    muted: list[float] = []
    svc._process_raw = timed
    for step in range(events // BATCH):
        for silent in (step & 1, 1 - (step & 1)):
            if silent:
                kept = len(service_ns)
                mute.on()
                muted.append(await cycle(step))
                mute.off()
                del service_ns[kept:]
            else:
                real.append(await cycle(step))
    svc._process_raw = process_raw
    recorded = sum(child._value.get() for child in children) - before
    observed = sum(bucket.get() for bucket in lob_only._buckets) - observed_before
    every = svc._md_latency_sample_every
    svc.running = False
    task.cancel()
    timer = timer_overhead()
    total = events // BATCH * BATCH
    batches = [range(phase + (2 * n + (n & 1)) * BATCH + 1, phase + (2 * n + (n & 1) + 1) * BATCH + 1) for n in range(total // BATCH)]
    expected = sum(batch[-1] // every - (batch[0] - 1) // every for batch in batches)
    return summarize(capture, units, real, muted, 3 * timer["mean"], replay_total) | {
        "events": total,
        "counted_events": recorded,
        "expected_observations": expected,
        "counted_observations": observed,
        "process_raw_ns": percentiles(np.asarray(service_ns)) | {"n": len(service_ns)},
        "timer_ns": timer,
        "exact": recorded == total and observed == expected,
    }


class BrokerDouble:
    """Answer every order at once with the ids a real Trade carries."""

    mode = "simulation"
    activate_ca = False

    def __init__(self) -> None:
        self.sent = 0

    def get_exchange(self, symbol: str) -> str:
        return "TSE"

    def validate_symbol(self, symbol: str) -> bool:
        return True

    def place_order(self, **order: Any) -> Any:
        self.sent += 1
        number = f"B{self.sent:09d}"
        return SimpleNamespace(
            status=SimpleNamespace(id=number, status="Submitted"),
            order=SimpleNamespace(id=number, ordno=number, seqno=f"S{self.sent:09d}"),
        )


class CodecDouble:
    def encode_side(self, side: Any) -> str:
        return "Buy" if int(side) == 0 else "Sell"

    def encode_tif(self, tif: Any) -> str:
        return "ROD"

    def encode_price_type(self, price_type: Any) -> str:
        return "LMT"


class OrderRig:
    """The real strategy runner, gateway, risk engine, order adapter, router and position store."""

    def __init__(self, directory: Path) -> None:
        symbols = directory / "symbols.yaml"
        rows = "".join(
            f"  - code: '{code}'\n    exchange: TSE\n    price_scale: 10000\n    tick_size: 0.01\n"
            for code in range(2330, 2350)
        )
        symbols.write_text("symbols:\n" + rows)
        os.environ["SYMBOLS_CONFIG"] = str(symbols)
        os.environ["HFT_ORDER_ID_MAP_PERSIST_PATH"] = str(directory / "orders.jsonl")
        os.environ["HFT_FILL_DEDUP_PERSIST_PATH"] = str(directory / "fills.jsonl")
        os.environ["HFT_ORDER_MODE"] = "sim"
        from hft_platform.contracts.strategy import Side
        from hft_platform.engine.event_bus import RingBufferBus
        from hft_platform.execution.positions import PositionStore
        from hft_platform.execution.router import ExecutionRouter
        from hft_platform.gateway.channel import LocalIntentChannel
        from hft_platform.gateway.dedup import IdempotencyStore
        from hft_platform.gateway.exposure import ExposureStore
        from hft_platform.gateway.policy import GatewayPolicy
        from hft_platform.gateway.service import GatewayService
        from hft_platform.order.adapter import OrderAdapter
        from hft_platform.risk.engine import RiskEngine
        from hft_platform.risk.storm_guard import StormGuard
        from hft_platform.strategy.runner import StrategyRunner

        config = directory / "config.yaml"
        config.write_text("{}\n")
        guard = StormGuard()
        self.broker = BrokerDouble()
        self.channel = LocalIntentChannel(maxsize=256, ttl_ms=0)
        self.positions = PositionStore()
        self.risk = RiskEngine(
            str(config), asyncio.Queue(), asyncio.Queue(), storm_guard=guard, position_provider=lambda *_: 0
        )
        self.adapter = OrderAdapter(str(config), asyncio.Queue(), self.broker, broker_codec=CodecDouble())
        self.adapter.running = True
        self.adapter.check_rate_limit = lambda: True
        self.adapter.per_symbol_rate_limiter = SimpleNamespace(check=lambda symbol: 0, record=lambda symbol: None)
        self.adapter._maybe_persist_order_id_map = lambda *a, **k: None
        policy = GatewayPolicy()
        policy._startup_holdoff_until = 0
        self.gateway = GatewayService(
            self.channel,
            self.risk,
            self.adapter,
            ExposureStore(),
            IdempotencyStore(persist_enabled=False),
            guard,
            policy,
        )
        self.runner = StrategyRunner(RingBufferBus(), self.channel, config_path=str(config))
        self.router = ExecutionRouter(
            RingBufferBus(),
            asyncio.Queue(),
            self.adapter.order_id_map,
            self.positions,
            self.adapter.on_terminal_state,
            cmd_trace_id_map=self.adapter._cmd_trace_id_map,
            default_account_id_provider=lambda: "synthetic",
        )
        self.router._maybe_persist_fill_dedup = lambda *a, **k: None
        rig = self

        class OneOrder:
            strategy_id = "unit01"
            symbols = {str(code) for code in range(2330, 2350)}
            enabled = True
            required_features: list[str] = []
            required_feature_profile = None

            def handle_event(self, ctx: Any, event: Any) -> list[Any]:
                side = Side.BUY if rig.offered & 1 else Side.SELL
                return [ctx.place_order(symbol=event[1], side=side, price=event[2], qty=1 + rig.offered % 3)]

        self.offered = 0
        self.runner.register(OneOrder())
        self.router_task = asyncio.create_task(self.router._run_router_loop())

    async def order(self, *, refused: bool = False, repeated_deal: bool = False) -> str:
        """Run one order to its fill and return its trace id. ``refused`` prices it beyond the risk limit."""
        from hft_platform.core import timebase
        from hft_platform.execution.normalizer import RawExecEvent

        self.offered += 1
        n = self.offered
        symbol = str(2330 + n % 20)
        price = 10**15 if refused else 1_000_000 + 500 * (n * 7919 % 97)
        await self.runner.process_event(("tick", symbol, price, 1, 0, 0, 0, timebase.now_ns(), 0))
        envelope = await self.channel.receive_raw()
        await self.gateway._process_envelope(envelope)
        if refused:
            if not self.adapter._api_queue.empty():
                raise RuntimeError("an order beyond the risk limit reached the adapter")
            return str(envelope.payload[13] if hasattr(envelope, "payload") else envelope.intent.trace_id)
        command = self.adapter._api_queue.get_nowait()
        if not await self.adapter._dispatch_to_api(command):
            raise RuntimeError("the broker double's order was refused")
        number, sequence = f"B{self.broker.sent:09d}", f"S{self.broker.sent:09d}"
        side = "Buy" if n & 1 else "Sell"
        qty = 1 + n % 3
        body = {"ordno": number, "seqno": sequence, "id": number, "action": side, "price": price / 1e4, "quantity": qty}
        status = {"status": {"status": "Submitted"}, "contract": {"code": symbol}, "order": body}
        deal = body | {"code": symbol, "seqno": f"D{n:09d}", "ts": time.time()}
        self.router.raw_queue.put_nowait(RawExecEvent("order", status, timebase.now_ns()))
        for _ in range(1 + repeated_deal):
            self.router.raw_queue.put_nowait(RawExecEvent("deal", deal, timebase.now_ns()))
        await self.router.raw_queue.join()
        return str(command.intent.trace_id)


ORDERS_PER_SESSION = 500


async def order_path(orders: int, captured: int, replay_total: int, directory: Path) -> dict[str, Any]:
    """New modules every ``ORDERS_PER_SESSION`` recorded orders.

    One adapter kept for thousands of orders scans its full id map on each order. That
    makes the order dearer, and would make the metric share look smaller than it is.
    """
    rig = OrderRig(directory)
    for _ in range(500):
        await rig.order()
    capture = Capture()
    capture.install()
    capture.active = True
    for _ in range(captured):
        await rig.order()
    capture.active = False
    capture.remove()
    rig.router_task.cancel()
    mute = Mute(capture)
    fills = rig.router.metrics.fills_total._value
    recorded = 0.0
    real: list[float] = []
    muted: list[float] = []
    wall: list[int] = []
    group = 10
    clock = time.perf_counter_ns
    for step in range(orders // group):
        if step % (ORDERS_PER_SESSION // group) == 0:
            rig.router_task.cancel()
            session = directory / f"session{step}"
            session.mkdir()
            rig = OrderRig(session)
            for _ in range(50):
                await rig.order()
        before = fills.get()
        for silent in (step & 1, 1 - (step & 1)):
            if silent:
                mute.on()
            start = time.process_time_ns()
            for _ in range(group):
                began = clock()
                await rig.order()
                if not silent:
                    wall.append(clock() - began)
            spent = (time.process_time_ns() - start) / group
            if silent:
                mute.off()
            (muted if silent else real).append(spent)
        recorded += fills.get() - before
    total = orders // group * group
    rig.router_task.cancel()
    timer = timer_overhead()
    return summarize(capture, captured, real, muted, 2 * timer["mean"], replay_total) | {
        "orders": total,
        "counted_fills": recorded,
        "order_wall_ns": percentiles(np.asarray(wall)) | {"n": len(wall)},
        "exact": recorded == total,
    }


def child(args: argparse.Namespace) -> int:
    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    from prometheus_client import Counter

    from hft_platform.observability import metrics

    report: dict[str, Any] = {"mode": args.mode, "buffered": metrics.Counter is not Counter, "uptime": os.getloadavg()}
    if report["buffered"] != (args.mode == "buffered"):
        raise SystemExit("the metric classes do not match the requested mode")
    with tempfile.TemporaryDirectory(prefix="unit01-overhead-") as directory:
        os.chdir(directory)
        if args.events:
            report["market_data"] = asyncio.run(market_data(args.events, 20_000, args.replay))
        if args.orders:
            report["order"] = asyncio.run(order_path(args.orders, 1_000, args.replay, Path(directory)))
    report["uptime_end"] = os.getloadavg()
    sys.stdout.write(json.dumps(report) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("original", "buffered", "both"), default="both")
    parser.add_argument("--events", type=int, default=1_000_000, help="recorded market-data events; 0 skips them")
    parser.add_argument("--orders", type=int, default=20_000, help="recorded orders; 0 skips them")
    parser.add_argument("--replay", type=int, default=1_000_000, help="timed writes per call site, at least")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        return child(args)
    exact = True
    for mode in ("original", "buffered") if args.mode == "both" else (args.mode,):
        command = [sys.executable, __file__, "--child", "--mode", mode]
        for name in ("events", "orders", "replay"):
            command += [f"--{name}", str(getattr(args, name))]
        env = os.environ | {
            "HFT_METRICS_BUFFERED": str(int(mode == "buffered")),
            "HFT_DIAG_TRACE_ENABLED": "0",
            "PYTHONHASHSEED": "0",
        }
        done = subprocess.run(command, env=env, cwd=ROOT, stdout=subprocess.PIPE, text=True, check=True)
        report = json.loads(done.stdout.splitlines()[-1])
        sys.stdout.write(json.dumps(report, indent=1) + "\n")
        exact = exact and all(report[part]["exact"] for part in ("market_data", "order") if part in report)
    return int(not exact)


if __name__ == "__main__":
    raise SystemExit(main())
