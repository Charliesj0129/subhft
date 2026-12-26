"""Lockstep rig: the Python R47 pipeline next to the compiled HotPathEngine.

The Python side is the production chain (MarketDataNormalizer -> LOBEngine ->
FeatureEngine -> StrategyRunner running the live R47_MAKER_TMF config). The
compiled side is HotPathEngine fed by QuotePacker with a manual clock. Both see
the same payloads, the same clock and the same broker feedback, so any
difference in a decision or in the compared state is a parity break.

numba's cold-cache JIT takes minutes, so the conftest fixture compiled_kernels
builds the kernels once per session (see _numba_warm) and calls warm_kernels()
to load them, all outside the per-test timeout.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import functools
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

import hft_platform.strategies.r47_maker as r47mod
from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.strategy import IntentType, RiskFeedback, Side
from hft_platform.core import timebase
from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.events import GapEvent
from hft_platform.feature.engine import FeatureEngine
from hft_platform.feed_adapter.lob_engine import LOBEngine
from hft_platform.feed_adapter.normalizer import MarketDataNormalizer, SymbolMetadata
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import r47 as K
from hft_platform.hotpath import risk as R
from hft_platform.hotpath.engine import HotPathEngine
from hft_platform.hotpath.ingest import QuotePacker
from hft_platform.hotpath.kernel import emit_intents
from hft_platform.hotpath.ring import HEAD
from hft_platform.strategy.runner import StrategyRunner

ROOT = Path(__file__).resolve().parents[3]
SYMBOL = "TMFL6"
STRATEGY_ID = "R47_MAKER_TMF"
PRICE_SCALE = 10_000
MS = 1_000_000

T0_NS = int(dt.datetime(2026, 11, 25, 1, 0, tzinfo=dt.timezone.utc).timestamp()) * 1_000_000_000
MONO0_NS = 1_000_000_000_000
T0_PRICE = 23000 * PRICE_SCALE

SIDE_OF = {0: Side.BUY, 1: Side.SELL}


class ManualClock:
    """One wall clock and one monotonic clock shared by both pipelines."""

    __slots__ = ("wall", "mono")

    def __init__(self) -> None:
        self.wall = T0_NS
        self.mono = MONO0_NS

    def now_ns(self) -> int:
        return self.wall

    def reset(self) -> None:
        self.wall = T0_NS
        self.mono = MONO0_NS

    def advance(self, ns: int) -> None:
        self.wall += ns
        self.mono += ns


def install_clock(monkeypatch: Any, clock: ManualClock) -> None:
    """Route every wall-clock read of the Python pipeline to `clock` (undone by monkeypatch)."""
    monkeypatch.setattr(timebase, "now_ns", clock.now_ns)
    monkeypatch.setattr(r47mod, "_now_ns", clock.now_ns)


def clear_engine_env(monkeypatch: Any) -> None:
    """Drop the operator environment that HotPathEngine and the runner read at construction."""
    for name in (
        "HFT_STALE_EVENT_THRESHOLD_MS",
        "HFT_LOB_LOCAL_TS",
        "HFT_TRADE_CLASSIFICATION_ENABLED",
        "HFT_DEFAULT_INTENT_TTL_MS",
        "HFT_MD_SYNTHETIC_SIDE",
        "HFT_STATS_TUPLE",
        "HFT_LOB_STATS_MODE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HFT_EVENT_MODE", "event")
    monkeypatch.setenv("HFT_ORDER_MODE", "disabled")


class BidAskPayload:
    __slots__ = ("code", "datetime", "bid_price", "bid_volume", "ask_price", "ask_volume")


class TickPayload:
    __slots__ = ("code", "datetime", "close", "volume", "total_volume", "simtrade", "intraday_odd")


def utc_datetime(ts_ns: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(ts_ns // 1_000_000_000, tz=dt.timezone.utc).replace(
        microsecond=(ts_ns % 1_000_000_000) // 1000
    )


def make_bidask(
    ts_ns: int,
    bids: list[tuple[int, int]],
    asks: list[tuple[int, int]],
    *,
    symbol: str = SYMBOL,
) -> BidAskPayload:
    """BidAsk payload in SDK shape: five Decimal levels per side, absent levels priced zero."""
    b = BidAskPayload()
    b.code = symbol
    b.datetime = utc_datetime(ts_ns)
    b.bid_price = [Decimal(p) for p, _ in bids] + [Decimal(0)] * (5 - len(bids))
    b.bid_volume = [q for _, q in bids] + [0] * (5 - len(bids))
    b.ask_price = [Decimal(p) for p, _ in asks] + [Decimal(0)] * (5 - len(asks))
    b.ask_volume = [q for _, q in asks] + [0] * (5 - len(asks))
    return b


def make_tick(ts_ns: int, close: int, volume: int, *, symbol: str = SYMBOL) -> TickPayload:
    t = TickPayload()
    t.code = symbol
    t.datetime = utc_datetime(ts_ns)
    t.close = Decimal(close)
    t.volume = volume
    t.total_volume = 0
    t.simtrade = False
    t.intraday_odd = False
    return t


@dataclass(slots=True)
class SimOrder:
    """One NEW intent the strategy emitted, as the simulated broker sees it."""

    oid: str
    coid: str
    intent_id: int
    side: Side
    price: int
    submitted: bool = False
    done: bool = False
    terminal_count: int = 0


@dataclass(slots=True)
class StepOutcome:
    py_new: list[tuple[int, int]] = field(default_factory=list)
    k_new: list[tuple[int, int]] = field(default_factory=list)
    py_cancel_sides: list[int] = field(default_factory=list)
    k_cancel_sides: list[int] = field(default_factory=list)
    py_dropped: bool = False
    kernel_rejected: bool = False
    new_orders: list[SimOrder] = field(default_factory=list)


def warm_kernels() -> None:
    """Run one throwaway engine through every compiled entry point a test calls from Python.

    Constructing the engine compiles the kernel itself. The small host-side helpers behind
    push_feedback, QuotePacker and take_commands compile on first call, so each is called once here:
    otherwise the first test on a worker pays for them inside its own timeout.
    """
    eng = HotPathEngine(
        [SYMBOL],
        [PRICE_SCALE],
        {
            "spread_threshold_pts": 5,
            "max_pos": 1,
            "queue_cancel_threshold": 1.0,
            "pe_danger_threshold": 0.0,
            "toxicity_max": 9999,
        },
        manual_clock=True,
        event_capacity=1 << 4,
        command_capacity=1 << 4,
        feedback_capacity=1 << 4,
    )
    open_risk(eng)
    eng.set_clock(T0_NS, MONO0_NS)
    QuotePacker(eng.events, eng.symbol_ids, eng.scales).push_bidask(SYMBOL, T0_NS, [23000.0], [1], [23001.0], [1])
    eng.drain()
    eng.cmds.cursors[HEAD] = 1
    eng.take_commands()
    R.risk_decide_new(eng.ctl, eng.rk, 0, 0, T0_PRICE, 1, T0_NS, MONO0_NS, 0, 0)
    R.p5_post_approve_code(eng.ctl, eng.rk, 0, 0, 1, R.SG_NORMAL)
    emit_new(eng, 0, 0, T0_PRICE, 1, T0_NS, MONO0_NS)


def emit_new(eng: HotPathEngine, symbol_id: int, side: int, price: int, qty: int, wall: int, mono: int) -> None:
    """Let the compiled kernel decide and write one NEW, called from Python with the types warm_kernels compiled."""
    ib = eng.state["ib"]
    ib[0, K.IB_KIND], ib[0, K.IB_SIDE], ib[0, K.IB_PRICE], ib[0, K.IB_QTY] = K.IBK_NEW, side, price, qty
    emit_intents(
        1,
        ib,
        eng.books,
        eng.state["st"],
        eng.state["g"],
        eng.cf,
        eng.ctl,
        eng.rk,
        eng.cmds.slots,
        eng.cmds.cursors,
        eng.cmds.mask,
        symbol_id,
        wall,
        mono,
        0,
    )


def open_risk(eng: HotPathEngine) -> None:
    """Permissive control state with no publisher running: every risk check passes, symbol 0 is enabled.

    The heartbeat limit is huge on purpose; without it the kernel treats the control plane as stale
    (S_STALE_CONTROL) and sends every NEW to the slow path.
    """
    eng.ctl[R.K_TRADING_ENABLED] = 1
    eng.ctl[R.K_MAX_LOTS] = 10**9
    eng.ctl[R.K_DL_OPEN_OK] = 1
    eng.ctl[R.K_DL_VALID_UNTIL] = 2**62
    eng.ctl[R.K_DL_BOUNDARY] = 2**62
    eng.ctl[R.K_PUBLISH_MAX_AGE] = 2**62
    eng.rk[0, R.RK_VALID] = 1
    eng.rk[0, R.RK_PRICE_CAP] = 10**15
    eng.rk[0, R.RK_MAX_NOTIONAL] = 10**17
    eng.rk[0, R.RK_PER_SYM_NOTIONAL] = 10**17
    eng.rk[0, R.RK_MULT] = 10
    eng.push_feedback(L.FBK_SYMBOL_ENABLE, 0, v0=1)


_yaml_safe_load = yaml.safe_load


@functools.lru_cache(maxsize=None)
def _parsed_yaml(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return _yaml_safe_load(f)


def _cached_safe_load(stream: Any) -> Any:
    """Parse each config file once per process; every caller still gets its own copy."""
    name = getattr(stream, "name", None)
    return copy.deepcopy(_parsed_yaml(name)) if isinstance(name, str) else _yaml_safe_load(stream)


class LockstepRig:
    """Python R47 pipeline and HotPathEngine driven by the same inputs."""

    @mock.patch.object(yaml, "safe_load", _cached_safe_load)
    def __init__(
        self,
        clock: ManualClock,
        *,
        cooldown_ms: int | None = None,
        mfg_z: float | None = None,
        max_pos: int | None = None,
    ) -> None:
        self.clock = clock
        self.loop = asyncio.new_event_loop()
        meta = SymbolMetadata(str(ROOT / "config" / "symbols.yaml"))
        front = dict(
            next(
                e
                for e in meta.meta.values()
                if "front_month" in (e.get("tags") or []) and "tmf" in (e.get("tags") or [])
            )
        )
        front["code"] = SYMBOL
        meta.apply_runtime_overlay([front])
        self.norm = MarketDataNormalizer()
        self.lob = LOBEngine()
        self.fe = FeatureEngine(emit_events=True)
        self.risk_q: asyncio.Queue = asyncio.Queue(maxsize=100_000)
        self.runner = StrategyRunner(
            bus=RingBufferBus(),
            risk_queue=self.risk_q,
            lob_engine=self.lob,
            feature_engine=self.fe,
            position_store=None,
            config_path=str(ROOT / "config" / "live" / "strategies.yaml"),
            symbol_metadata=meta,
        )
        self.strat = next(s for s in self.runner.strategies if s.strategy_id == STRATEGY_ID)
        self.strat.symbols = {SYMBOL}
        if cooldown_ms is not None:
            self.strat._QUOTE_COOLDOWN_NS = cooldown_ms * MS
        if mfg_z is not None:
            self.strat._mfg_skew_z_thresh = mfg_z
        if max_pos is not None:
            self.strat._max_pos = max_pos
        st = self.strat
        self.params = {
            "quote_cooldown_ms": st._QUOTE_COOLDOWN_NS // MS,
            "max_pos": st._max_pos,
            "spread_threshold_pts": st._spread_thresh_scaled // PRICE_SCALE,
            "stale_quote_max_ticks": st._stale_quote_max_scaled // PRICE_SCALE,
            "qi_skew_threshold": st._qi_skew_thresh,
            "qi_widen_ticks": st._qi_widen_ticks,
            "pe_danger_threshold": st._pe_danger,
            "queue_cancel_threshold": st._queue_cancel_thresh,
            "mfg_skew_z_threshold": st._mfg_skew_z_thresh,
            "mfg_ema_alpha": st._mfg_ema,
            "toxicity_max": st._toxicity_max,
        }
        self.eng = HotPathEngine(
            [SYMBOL],
            [PRICE_SCALE],
            self.params,
            manual_clock=True,
            event_capacity=1 << 10,
            command_capacity=1 << 10,
            feedback_capacity=1 << 10,
        )
        eng = self.eng
        open_risk(eng)
        self.packer = QuotePacker(eng.events, eng.symbol_ids, eng.scales)
        self.orders: dict[str, SimOrder] = {}
        self._oid_seq = 0
        self._fill_seq = 0
        self.sync_clock()

    def close(self) -> None:
        self.loop.close()

    def sync_clock(self) -> None:
        self.eng.set_clock(self.clock.wall, self.clock.mono)

    def advance(self, ns: int) -> None:
        self.clock.advance(ns)
        self.sync_clock()

    def _run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def kstate(self) -> dict[str, Any]:
        st = self.eng.state["st"][0]
        fl = self.eng.state["fl"][0]
        g = self.eng.state["g"]
        return {
            "pend_b": int(st[K.ST_PEND_B]),
            "pend_s": int(st[K.ST_PEND_S]),
            "last_bid": int(st[K.ST_LAST_BID]) or None,
            "last_ask": int(st[K.ST_LAST_ASK]) or None,
            "last_q": int(st[K.ST_LAST_Q_NS]),
            "pos": int(st[K.ST_POS]),
            "qiw": (int(g[K.G_QIW_B]), int(g[K.G_QIW_S])),
            "pe_h": float(fl[K.FL_PE_H]),
            "pe_warm": bool(st[K.ST_PE_WARM]),
            "mfg_z": float(fl[K.FL_MFG_Z]),
            "stats": int(g[K.G_STATS]),
            "fe_q": int(st[K.ST_FE_QNEXT]),
            "fe_known": bool(st[K.ST_FE_HAS_PREV]),
        }

    def pstate(self) -> dict[str, Any]:
        s = self.strat
        pe = s._pe_states.get(SYMBOL)
        mfg = s._mfg_states.get(SYMBOL)
        return {
            "pend_b": s._pending_buy.get(SYMBOL, 0),
            "pend_s": s._pending_sell.get(SYMBOL, 0),
            "last_bid": s._last_bid.get(SYMBOL),
            "last_ask": s._last_ask.get(SYMBOL),
            "last_q": s._last_quote_ns.get(SYMBOL, 0),
            "pos": s._local_pos.get(SYMBOL, 0),
            "qiw": (s._qi_widen_bid, s._qi_widen_ask),
            "pe_h": pe.h if pe else 1.0,
            "pe_warm": pe.warmed_up if pe else False,
            "mfg_z": mfg.capitulation_z if mfg else 0.0,
            "stats": s._stats_count,
            "fe_q": int(self.fe._quality_flags_next.get(SYMBOL, 0)),
            "fe_known": SYMBOL in self.fe._states,
        }

    def state_diff(self) -> dict[str, tuple[Any, Any]]:
        """Keys whose Python value differs from the kernel value, as (python, kernel)."""
        p, k = self.pstate(), self.kstate()
        return {key: (p[key], k[key]) for key in p if p[key] != k[key]}

    def market(self, payload: Any, *, delivery_lag_ns: int = 0) -> StepOutcome:
        """Normalize and pack at the current clock, deliver `delivery_lag_ns` later."""
        out = StepOutcome()
        is_tick = isinstance(payload, TickPayload)
        ev = self.norm.normalize_tick(payload) if is_tick else self.norm.normalize_bidask(payload)
        pushed = self.packer.push_payload(payload)
        out.py_dropped = ev is None
        out.kernel_rejected = not pushed
        if delivery_lag_ns:
            self.advance(delivery_lag_ns)
        py_intents: list[Any] = []
        if ev is not None:
            self._run(self._python_market(ev, is_tick))
        while not self.risk_q.empty():
            py_intents.append(self.risk_q.get_nowait())
        self.eng.drain()
        k_ops = list(self.eng.take_commands())
        out.py_new = [(int(i.side), int(i.price)) for i in py_intents if int(i.intent_type) == int(IntentType.NEW)]
        out.py_cancel_sides = sorted(
            {
                int(self.orders[i.target_order_id].side)
                for i in py_intents
                if int(i.intent_type) == int(IntentType.CANCEL)
            }
        )
        out.k_new = [(c.side, c.price) for c in k_ops if c.kind == L.OP_NEW]
        out.k_cancel_sides = sorted({c.side for c in k_ops if c.kind in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE)})
        for intent in py_intents:
            if int(intent.intent_type) == int(IntentType.NEW):
                out.new_orders.append(self._register(intent))
        return out

    async def _python_market(self, ev: Any, is_tick: bool) -> None:
        if is_tick:
            self.lob.process_event(ev)
            if ev.trade_direction != 0:
                self.fe.on_tick(ev.symbol, ev.price, ev.volume, ev.trade_direction, ev.trade_confidence)
            await self.runner.process_event(ev)
            return
        stats = self.lob.process_event(ev)
        update = self.fe.process_lob_update(ev, stats, local_ts_ns=ev.meta.local_ts) if stats is not None else None
        await self.runner.process_event(ev)
        if stats is not None:
            await self.runner.process_event(stats)
        if update is not None:
            await self.runner.process_event(update)

    def _register(self, intent: Any) -> SimOrder:
        self._oid_seq += 1
        oid = f"O{self._oid_seq:08d}"
        order = SimOrder(
            oid=oid,
            coid=f"{STRATEGY_ID}:{intent.intent_id}",
            intent_id=int(intent.intent_id),
            side=intent.side,
            price=int(intent.price),
        )
        self.orders[oid] = order
        return order

    def _tracked(self, side: int) -> int:
        s = self.strat
        if side == 0:
            return int(bool(s._inflight_buy_oids.get(SYMBOL)) or bool(s._active_buy_oid.get(SYMBOL)))
        return int(bool(s._inflight_sell_oids.get(SYMBOL)) or bool(s._active_sell_oid.get(SYMBOL)))

    def push_tracked(self) -> None:
        self.eng.push_feedback(L.FBK_TRACKED, 0, v0=self._tracked(0), v1=self._tracked(1))
        self.eng.drain()

    def _order_event(self, order: SimOrder, status: OrderStatus, remaining: int) -> OrderEvent:
        return OrderEvent(
            order_id=order.oid,
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            status=status,
            submitted_qty=1,
            filled_qty=0,
            remaining_qty=remaining,
            price=order.price,
            side=order.side,
            ingest_ts_ns=self.clock.wall,
            broker_ts_ns=self.clock.wall,
            client_order_id=order.coid,
        )

    def submitted(self, order: SimOrder) -> None:
        self._run(self.runner.process_event(self._order_event(order, OrderStatus.SUBMITTED, 1)))
        order.submitted = True
        self.push_tracked()

    def fill(self, order: SimOrder) -> None:
        self._fill_seq += 1
        event = FillEvent(
            fill_id=f"F{self._fill_seq:08d}",
            account_id="X",
            order_id=order.oid,
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            side=order.side,
            qty=1,
            price=order.price,
            fee=0,
            tax=0,
            ingest_ts_ns=self.clock.wall,
            match_ts_ns=self.clock.wall,
            client_order_id=order.coid,
        )
        self._run(self.runner.process_event(event))
        self.eng.push_feedback(L.FBK_FILL, 0, side=int(order.side), qty=1)
        order.done = True
        self.push_tracked()

    def terminal(self, order: SimOrder, status: OrderStatus, remaining: int) -> bool:
        """Deliver CANCELLED or FAILED; returns whether the kernel was told to skip the decrement."""
        skip = order.coid in self.strat._ttl_released_keys
        self._run(self.runner.process_event(self._order_event(order, status, remaining)))
        self.eng.push_feedback(
            L.FBK_TERMINAL,
            0,
            side=int(order.side),
            remaining=remaining,
            flags=L.FBF_SKIP_DECREMENT if skip else 0,
        )
        order.done = True
        order.terminal_count += 1
        self.push_tracked()
        return skip

    def risk_feedback(
        self,
        *,
        side: Side | None,
        reason: str,
        was_approved: bool,
        intent_id: int,
    ) -> None:
        """RiskFeedback goes straight to the strategy, the call the runner's consumer makes."""
        feedback = RiskFeedback(
            intent_id=intent_id,
            strategy_id=STRATEGY_ID,
            symbol=SYMBOL,
            reason_code=reason,
            timestamp_ns=self.clock.wall,
            side=side,
            was_approved=was_approved,
        )
        self.strat.on_risk_feedback(feedback)
        flags = 0
        if was_approved:
            flags |= L.FBF_WAS_APPROVED
        if side is None:
            flags |= L.FBF_SIDE_NONE
        self.eng.push_feedback(L.FBK_RISK_FEEDBACK, 0, side=int(side) if side is not None else 0, flags=flags)
        self.eng.drain()

    def feature_flags(self, how: str) -> None:
        """FeatureEngine.mark_gap / mark_gap_all / reset_symbol and the kernel's FBK_FEATURE_FLAGS for it."""
        if how == "gap":
            self.fe.mark_gap(SYMBOL)
            self.eng.push_feedback(L.FBK_FEATURE_FLAGS, 0, v0=L.QUALITY_GAP)
        elif how == "gap_all":
            self.fe.mark_gap_all()
            self.eng.push_feedback(L.FBK_FEATURE_FLAGS, -1, v0=L.QUALITY_GAP)
        elif how == "reset":
            self.fe.reset_symbol(SYMBOL)
            self.eng.push_feedback(L.FBK_FEATURE_FLAGS, 0, v0=L.QUALITY_STATE_RESET)
        else:
            raise ValueError(how)
        self.eng.drain()

    def gap(self) -> None:
        event = GapEvent(missed_count=3, first_missed_seq=10, last_missed_seq=12, ts=self.clock.wall)
        self._run(self.runner.process_event(event))
        self.eng.push_feedback(L.FBK_GAP, 0)
        self.eng.drain()
