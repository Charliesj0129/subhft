"""Replay a stretch of recorded quotes and print each order from creation to its end.

    make replay                                     # 10 minutes, the live strategy file
    make replay ARGS="--day 2026-04-15 --at 09:30 --minutes 5"
    make replay ARGS="--order 7"                    # one order only

The real StrategyRunner, RiskEngine, OrderAdapter, ExecutionRouter and PositionStore run on recorded time.
The broker is a class in this file: nothing logs in and nothing leaves the process. An order fills when the
opposite quote reaches its price, or a trade prints beyond it, so fills show the path of an order and say
nothing about profit. Not started here: gateway, StormGuard's feed watch, reconciliation, recorder.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import heapq
import itertools
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
TAIPEI = ZoneInfo("Asia/Taipei")
RESERVED_FROM = dt.datetime(2026, 11, 6, 13, 45, tzinfo=TAIPEI)
SCALE = 10_000
NS = 1_000_000_000
BUY_FLAG, TRADE, DEPTH, SNAPSHOT = 1 << 29, 2, 1, 4
POINT_VALUE = {"TMF": 10, "MXF": 50, "TXF": 200}
BROKER_DELAY_NS = 40_000_000
SETTLE_LIMIT = 20_000


class RecordedTime:
    """The clock of the replay: time stands still until the next recorded event."""

    def __init__(self, start_ns: int) -> None:
        self.now = start_ns
        self._zero = start_ns - 100_000 * NS

    def at_monotonic(self, seconds: float) -> int:
        """The recorded time at which the monotonic clock reads this."""
        return self._zero + int(seconds * NS) + 1_000

    @contextlib.contextmanager
    def installed(self) -> Iterator[None]:
        """Let every reader of the time module see recorded time."""
        fakes = {
            "time_ns": lambda: self.now,
            "time": lambda: self.now / NS,
            "monotonic_ns": lambda: self.now - self._zero,
            "monotonic": lambda: (self.now - self._zero) / NS,
        }
        real = {name: getattr(time, name) for name in fakes}
        for name, fake in fakes.items():
            setattr(time, name, fake)
        try:
            yield
        finally:
            for name, function in real.items():
                setattr(time, name, function)


class Story:
    """What happened to each order, in recorded time."""

    def __init__(self, clock: RecordedTime) -> None:
        self.clock = clock
        self.orders: dict[int, dict[str, Any]] = {}
        self.by_broker_id: dict[str, int] = {}

    def start(self, intent: Any, book: str) -> None:
        side, price = intent.side.name, intent.price / SCALE
        title = f"{side} {intent.qty} {intent.symbol} @ {price:g}  {intent.strategy_id}"
        self.orders[intent.intent_id] = {"title": title, "at": self.clock.now, "steps": [], "end": "still open"}
        self.add(intent.intent_id, f"strategy   {intent.intent_type.name}, book {book}")

    def add(self, number: int | None, text: str, end: str = "") -> None:
        order = self.orders.get(number) if number is not None else None
        if order is None:
            return
        order["steps"].append(f"    +{(self.clock.now - order['at']) / NS:8.3f}s  {text}")
        if end:
            order["end"] = end

    def lines(self, number: int) -> list[str]:
        order = self.orders[number]
        begun = dt.datetime.fromtimestamp(order["at"] / NS, TAIPEI)
        return [f"#{number}  {begun:%H:%M:%S.%f}  {order['title']}  -> {order['end']}", *order["steps"]]


class PaperBroker:
    """Answers like the broker client, inside this process."""

    mode = "simulation"
    logged_in = True

    def __init__(self, clock: RecordedTime, story: Story) -> None:
        self.clock, self.story = clock, story
        self.resting: dict[str, dict[str, Any]] = {}
        self.reports: list[tuple[int, int, str, dict[str, Any]]] = []
        self._ids = itertools.count(1)

    def get_exchange(self, _symbol: str) -> str:
        return "FUT"

    def _report(self, topic: str, data: dict[str, Any]) -> None:
        heapq.heappush(self.reports, (self.clock.now + BROKER_DELAY_NS, next(self._ids), topic, data))

    def _status(self, order: dict[str, Any], status: str) -> None:
        body = {"action": order["action"], "price": order["price"], "quantity": order["qty"]}
        report = {
            "ord_no": order["id"],
            "status": {"status": status},
            "contract": {"code": order["code"]},
            "order": body,
        }
        self._report("order", report)

    def place_order(self, **call: Any) -> dict[str, str]:
        broker_id = f"R{next(self._ids)}"
        order = {"id": broker_id, "code": call["contract_code"], **{k: call[k] for k in ("action", "price", "qty")}}
        self.resting[broker_id] = order
        self._status(order, "Submitted")
        return {"seq_no": broker_id, "ord_no": broker_id, "order_id": broker_id}

    def cancel_order(self, trade: dict[str, str]) -> dict[str, str]:
        order = self.resting.pop(trade["ord_no"], None)
        if order is None:
            self.story.add(self.story.by_broker_id.get(trade["ord_no"]), "broker     cancel came after the end")
        else:
            self._status(order, "Cancelled")
        return trade

    def match(self, bid: float, ask: float, trade: float | None) -> None:
        """Fill what the market reached."""
        for order in list(self.resting.values()):
            buy, price = order["action"] == "Buy", order["price"]
            reached = ask <= price if buy else bid >= price
            beyond = trade is not None and (trade < price if buy else trade > price)
            if reached or beyond:
                del self.resting[order["id"]]
                deal = {"code": order["code"], "action": order["action"], "price": price, "quantity": order["qty"]}
                deal |= {
                    "seq_no": f"F{order['id']}",
                    "ord_no": order["id"],
                    "account_id": "paper",
                    "ts": self.clock.now,
                }
                self._report("deal", deal)


def quotes(path: Path, start_ns: int, end_ns: int) -> Iterator[tuple[int, np.ndarray, np.ndarray, list[Any]]]:
    """Yield (time, bids, asks, trades) for each recorded moment; levels are [scaled price, quantity].

    The export writes every visible level at every moment and does not delete the ones that left the window,
    so a moment replaces the book instead of updating it.
    """
    rows = np.load(path, allow_pickle=False)["data"]
    if len(rows) and int(rows["exch_ts"].max()) >= RESERVED_FROM.timestamp() * NS:
        raise SystemExit(
            f"{path.name} reaches past {RESERVED_FROM:%Y-%m-%d %H:%M}: that data is reserved, pick an earlier day"
        )
    stamps = rows["exch_ts"]
    edges = np.flatnonzero(np.diff(stamps)) + 1
    book: dict[bool, dict[int, int]] = {True: {}, False: {}}
    for moment in np.split(rows, edges):
        now = int(moment["exch_ts"][0])
        if now >= end_ns:
            return
        trades: list[tuple[int, int, int]] = []
        levels: dict[bool, dict[int, int]] = {True: {}, False: {}}
        for event, price, qty in zip(moment["ev"].tolist(), moment["px"].tolist(), moment["qty"].tolist(), strict=True):
            kind, buy, scaled = event & 0xFF, bool(event & BUY_FLAG), round(price * SCALE)
            if kind == TRADE:
                trades.append((scaled, int(qty), 1 if buy else -1))
            elif kind in (DEPTH, SNAPSHOT) and qty > 0:
                levels[buy][scaled] = int(qty)
        book = {side: levels[side] or book[side] for side in book}
        if now >= start_ns:
            bids, asks = sorted(book[True].items(), reverse=True)[:5], sorted(book[False].items())[:5]
            yield now, np.array(bids, dtype=np.int64), np.array(asks, dtype=np.int64), trades


class SameTurn(ThreadPoolExecutor):
    """Runs a job where it is submitted, so the result does not depend on how fast a thread starts."""

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        done: Future[Any] = Future()
        try:
            done.set_result(fn(*args, **kwargs))
        except Exception as error:
            done.set_exception(error)
        return done


class Tap(asyncio.Queue[Any]):
    """A queue that shows what passes."""

    def __init__(self, seen: Any) -> None:
        super().__init__()
        self._seen = seen

    def _put(self, item: Any) -> None:
        self._seen(item)
        super()._put(item)


def configure(work: Path, symbol: str) -> None:
    """Point every path the components read or write into a temporary directory."""
    entry = {"code": symbol, "exchange": "FUT", "product_type": "future", "tick_size": 1, "price_scale": SCALE}
    entry["point_value"] = POINT_VALUE[symbol[:3]]
    (work / "symbols.yaml").write_text(yaml.safe_dump({"symbols": [entry]}))
    os.environ |= {
        "SYMBOLS_CONFIG": str(work / "symbols.yaml"),
        "HFT_ORDER_ID_MAP_PERSIST_PATH": str(work / "orders.jsonl"),
        "HFT_FILL_DEDUP_PERSIST_PATH": str(work / "fills.jsonl"),
        "HFT_CLICKHOUSE_ENABLED": "0",
    }
    os.chdir(work)


async def replay(path: Path, symbol: str, start_ns: int, end_ns: int, clock: RecordedTime, strategies: Path) -> Story:
    """Run the components over the recorded quotes."""
    from hft_platform.contracts.execution import FillEvent, OrderEvent, PositionDelta
    from hft_platform.contracts.strategy import IntentType
    from hft_platform.engine.event_bus import RingBufferBus
    from hft_platform.events import BidAskEvent, MetaData, TickEvent
    from hft_platform.execution.normalizer import RawExecEvent
    from hft_platform.execution.positions import PositionStore
    from hft_platform.execution.router import ExecutionRouter
    from hft_platform.feature.engine import FeatureEngine
    from hft_platform.feed_adapter.lob_engine import LOBEngine
    from hft_platform.feed_adapter.shioaji.order_codec import ShioajiOrderCodec
    from hft_platform.order.adapter import OrderAdapter
    from hft_platform.order.broker_worker import BrokerCallPool
    from hft_platform.risk.engine import RiskEngine
    from hft_platform.strategy.runner import StrategyRunner

    class SameTurnCalls(BrokerCallPool):
        def submit(self, run: Any, reject: Any, *, safety: bool = False) -> None:
            run()

    story, top = Story(clock), {"book": "none"}
    broker = PaperBroker(clock, story)
    owner_of: dict[str, str] = {}

    def number_of(broker_id: Any) -> int | None:
        key = owner_of.get(str(broker_id), "")
        return int(key.rpartition(":")[2]) if key.rpartition(":")[2].isdecimal() else None

    def on_intent(item: Any) -> None:
        if item.intent_type == IntentType.CANCEL:
            story.add(number_of(item.target_order_id), f"strategy   asks to cancel, book {top['book']}")
        else:
            story.start(item, top["book"])

    def on_command(item: Any) -> None:
        cancel = item.intent.intent_type == IntentType.CANCEL
        number = number_of(item.intent.target_order_id) if cancel else item.intent.intent_id
        story.add(number, "risk       cancel passed" if cancel else "risk       approved")

    def on_feedback(item: Any) -> None:
        story.add(item.intent_id, f"refused    {item.reason_code}", end=f"refused: {item.reason_code}")

    bus = RingBufferBus()
    intents, commands, raw, refusals = Tap(on_intent), Tap(on_command), asyncio.Queue(), Tap(on_feedback)
    positions, lob, features = PositionStore(), LOBEngine(), FeatureEngine()
    adapter = OrderAdapter(
        str(ROOT / "config/base/order_adapter.yaml"), commands, broker, owner_of, broker_codec=ShioajiOrderCodec()
    )
    adapter._broker_pool = SameTurnCalls()
    asyncio.get_running_loop().set_default_executor(SameTurn())
    risk = RiskEngine(str(ROOT / "config/base/strategy_limits.yaml"), intents, commands, position_provider=positions)
    router = ExecutionRouter(bus, raw, owner_of, positions, adapter.on_terminal_state)
    router.set_risk_engine(risk)
    router.set_fill_tracker(adapter)
    runner = StrategyRunner(
        bus, intents, lob_engine=lob, position_store=positions, feature_engine=features, config_path=str(strategies)
    )
    for strategy in runner.strategies:
        strategy.symbols = {symbol}
    risk._rejection_sink = refusals
    adapter.set_rejection_sink(refusals)
    runner.set_rejection_sink(refusals)
    runner.set_rejection_queue(refusals)

    async def watch() -> None:
        position = 0
        async for event in bus.consume(start_cursor=-1, consumer_name="replay_orders"):
            if isinstance(event, OrderEvent):
                ended = event.status.name if event.status.name in ("CANCELLED", "FAILED", "FILLED") else ""
                text = f"broker     {event.status.name}, broker id {event.order_id}"
                story.add(number_of(event.order_id), text, end=ended.lower())
            elif isinstance(event, FillEvent):
                text = f"{event.qty} @ {event.price / SCALE:g}"
                story.add(number_of(event.order_id), f"fill       {text}, position {position:+d}", end=f"filled {text}")
            elif isinstance(event, PositionDelta):
                position = event.net_qty

    tasks = [asyncio.create_task(job) for job in (risk.run(), adapter.run(), router.run(), runner.run(), watch())]
    tasks.append(asyncio.create_task(runner._run_rejection_consumer()))

    async def settle() -> None:
        quiet = 0
        for _ in range(SETTLE_LIMIT):
            await asyncio.sleep(0)
            for task in tasks:
                if task.done():
                    task.result()
                    raise RuntimeError(f"a component stopped: {task}")
            waiting = any(queue._unfinished_tasks for queue in (intents, commands, raw, refusals))
            quiet = 0 if waiting or runner._consumer_seq < bus.cursor else quiet + 1
            if quiet > 3:
                return
        raise RuntimeError("the components did not come to rest between two quotes")

    def next_timer() -> int:
        pending = [timer.when() for timer in asyncio.get_running_loop()._scheduled if not timer.cancelled()]
        return clock.at_monotonic(min(pending)) if pending else sys.maxsize

    async def advance(until: int) -> None:
        while True:
            report = broker.reports[0][0] if broker.reports else sys.maxsize
            moment = min(report, next_timer())
            if moment > until:
                break
            clock.now = max(clock.now, moment)
            if report <= clock.now:
                _, _, topic, data = heapq.heappop(broker.reports)
                raw.put_nowait(RawExecEvent(topic, data, clock.now))
            await settle()
        clock.now = until

    seq = itertools.count(1)
    try:
        for now, bids, asks, trades in quotes(path, start_ns, end_ns):
            await advance(now)
            for price, qty, direction in trades:
                meta = MetaData(seq=next(seq), source_ts=now, local_ts=now)
                tick = TickEvent(meta=meta, symbol=symbol, price=price, volume=qty, trade_direction=direction)
                lob.process_event(tick)
                bus.publish_nowait(tick)
            if len(bids) and len(asks):
                top["book"] = f"{bids[0][0] / SCALE:g} x {asks[0][0] / SCALE:g}"
                meta = MetaData(seq=next(seq), source_ts=now, local_ts=now)
                event = BidAskEvent(meta=meta, symbol=symbol, bids=bids, asks=asks)
                stats = lob.process_event(event)
                update = features.process_lob_update(event, stats, local_ts_ns=now) if stats is not None else None
                for item in (event, stats, update):
                    if item is not None:
                        bus.publish_nowait(item)
                last = trades[-1][0] / SCALE if trades else None
                broker.match(bids[0][0] / SCALE, asks[0][0] / SCALE, last)
            await settle()
        await advance(clock.now + NS)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return story


def find_day(data: Path, day: str) -> Path:
    """The recorded file of a day; the front month is the one with the most rows, so the largest file."""
    if "sealed" in str(data.resolve()):
        raise SystemExit("sealed research data is not for replays")
    found = sorted(data.glob(f"*/*_{day}_l2.hftbt.npz"), key=lambda path: path.stat().st_size)
    found = [path for path in found if path.name[:3] == "TMF"] or found
    if not found:
        days = sorted({path.name.split("_")[1] for path in data.glob("*/*_l2.hftbt.npz")})
        raise SystemExit(f"no recording of {day} under {data}. Recorded days: {', '.join(days) or 'none'}")
    return found[-1]


def recordings() -> Path:
    """research/data is not in git, so a worktree uses the folder of the main checkout."""
    dot_git = ROOT / ".git"
    main = ROOT
    if dot_git.is_file():
        main = Path(dot_git.read_text().split(":", 1)[1].strip()).parents[2]
    return main / "research" / "data" / "raw"


def main() -> int:
    """Replay and print."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--day", default="2026-04-08", help="YYYY-MM-DD")
    parser.add_argument("--at", default="09:00", help="start, Taipei time")
    parser.add_argument("--minutes", type=float, default=10)
    parser.add_argument("--data", type=Path, default=None, help="folder with <contract>/<CODE>_<day>_l2.hftbt.npz")
    parser.add_argument("--strategies", type=Path, default=ROOT / "config/live/strategies.yaml")
    parser.add_argument("--order", type=int, default=None, help="print this order only")
    parser.add_argument("--show", type=int, default=5, help="how many orders to print; the file has all")
    parser.add_argument("--out", type=Path, default=ROOT / ".runtime/replay_orders.txt")
    parser.add_argument("--log", action="store_true", help="let the components log")
    args = parser.parse_args()
    begin = dt.datetime.fromisoformat(f"{args.day}T{args.at}").replace(tzinfo=TAIPEI)
    finish = begin + dt.timedelta(minutes=args.minutes)
    if finish > RESERVED_FROM:
        raise SystemExit(f"data from {RESERVED_FROM:%Y-%m-%d %H:%M} on is reserved: pick an earlier time")
    path = find_day((args.data or recordings()).resolve(), args.day)
    symbol = re.split("_", path.name)[0]
    strategies, out = args.strategies.resolve(), args.out.resolve()
    if not args.log:
        import structlog

        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    clock = RecordedTime(int(begin.timestamp()) * NS)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="replay_orders_") as work, clock.installed():
        configure(Path(work), symbol)
        story = asyncio.run(replay(path, symbol, clock.now, int(finish.timestamp()) * NS, clock, strategies))
        os.chdir(ROOT)
    ends: dict[str, int] = {}
    for order in story.orders.values():
        end = re.split(r"[:@] ?(?=\S*[=\d])| \d", order["end"])[0]
        ends[end] = ends.get(end, 0) + 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(line for number in story.orders for line in [*story.lines(number), ""]))
    shown = [args.order] if args.order is not None else list(story.orders)[: args.show]
    for number in shown:
        if number not in story.orders:
            raise SystemExit(
                f"no order #{number}; this stretch has {min(story.orders, default=0)}..{max(story.orders, default=0)}"
            )
        print("\n".join([*story.lines(number), ""]))
    counts = (
        ", ".join(f"{count} {end}" for end, count in sorted(ends.items(), key=lambda pair: -pair[1])) or "no orders"
    )
    print(
        f"{symbol} {begin:%Y-%m-%d %H:%M}-{finish:%H:%M}: {len(story.orders)} orders ({counts}); "
        f"{time.perf_counter() - started:.1f}s; all of them: {out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
