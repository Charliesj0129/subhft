"""Compiled ``MakerEngine`` day loop: the engine's own fill, queue and latency rules over event columns.

``MakerEngine._run_day`` stays the definition. This kernel repeats it statement for statement for the case it can
represent exactly, :class:`QueueDepletionFill` with a literal queue fraction and a strategy listed in
``_STRATEGIES``; :func:`run_day` returns ``None`` for anything else and the engine runs the Python loop. It is a
backtest, not a screen: every trade goes through the queue-depletion model and every order through the latency queue.

A strategy's Python object remains the owner of its state. The kernel loads it before a segment and stores it
after, so ``set_active_symbol``, ``flatten_position`` and counters read afterwards behave as in the Python loop.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np
from numba import njit
from numpy.typing import NDArray

from research.backtest.fill_models import QueueDepletionFill
from research.data_pipeline.columnar import BIDASK, TICK, ColumnarRead, IntArray

if TYPE_CHECKING:
    from research.backtest.maker_engine import TickData

_CHUNK = 65_536
_EXACT_FLOAT_INT = 2**52
_BUY, _SELL = 0, 1
_SIDES = ("buy", "sell")


@dataclass(frozen=True, slots=True)
class EventColumns:
    """One segment's engine events: quotes with both sides, and trades, in the order the reader kept them."""

    exch_ts: IntArray
    is_trade: NDArray[np.bool_]
    bid_price: IntArray
    ask_price: IntArray
    bid_qty: IntArray
    ask_qty: IntArray
    trade_price: IntArray
    trade_volume: IntArray
    scale: int

    def __len__(self) -> int:
        return len(self.exch_ts)

    def __iter__(self) -> Iterator[TickData]:
        """The same ``TickData`` objects ``ClickHouseSource`` builds from rows, made a chunk at a time."""
        from research.backtest.maker_engine import TickData  # noqa: PLC0415 - maker_engine imports this module

        scale = self.scale
        for at in range(0, len(self), _CHUNK):
            part = slice(at, at + _CHUNK)
            for ts, trade, bid, ask, bid_qty, ask_qty, price, volume in zip(
                self.exch_ts[part].tolist(),
                self.is_trade[part].tolist(),
                self.bid_price[part].tolist(),
                self.ask_price[part].tolist(),
                self.bid_qty[part].tolist(),
                self.ask_qty[part].tolist(),
                self.trade_price[part].tolist(),
                self.trade_volume[part].tolist(),
                strict=True,
            ):
                yield TickData(ts, bid, ask, bid_qty, ask_qty, price, volume, trade, scale)

    @classmethod
    def from_read(cls, read: ColumnarRead, scale: int) -> EventColumns:
        columns, kept = read.columns, read.kept
        kind = columns.kind[kept]
        trade = kind == columns.kind_code(TICK)
        quote = kind == columns.kind_code(BIDASK)
        quote &= (columns.book_lengths(0, kept) > 0) & (columns.book_lengths(1, kept) > 0)
        rows = kept[trade | quote]
        trade = trade[trade | quote]
        quotes = rows[~trade]
        top = []
        for column in range(4):
            if len(quotes) and int(columns.book_lengths(column, quotes).min()) == 0:
                raise IndexError("a BidAsk row has a price level without a volume")
            level = np.zeros(len(rows), dtype=np.int64)
            level[~trade] = columns.values[column][columns.offsets[column][quotes]]
            top.append(level)
        return cls(
            exch_ts=columns.exch_ts[rows],
            is_trade=trade,
            bid_price=top[0],
            ask_price=top[1],
            bid_qty=top[2],
            ask_qty=top[3],
            trade_price=np.where(trade, columns.price[rows], 0),
            trade_volume=np.where(trade, columns.volume[rows], 0),
            scale=scale,
        )

    @classmethod
    def from_ticks(cls, events: Sequence[TickData]) -> EventColumns:
        """Columns of ready-made events, which must share one price scale."""
        scales = {e.scale for e in events}
        if len(scales) > 1:
            raise ValueError(f"events mix price scales {sorted(scales)}")

        def _column(name: str) -> IntArray:
            return np.array([getattr(e, name) for e in events], dtype=np.int64)

        return cls(
            exch_ts=_column("exch_ts"),
            is_trade=np.array([e.is_trade for e in events], dtype=np.bool_),
            bid_price=_column("bid_price"),
            ask_price=_column("ask_price"),
            bid_qty=_column("bid_qty"),
            ask_qty=_column("ask_qty"),
            trade_price=_column("trade_price"),
            trade_volume=_column("trade_volume"),
            scale=scales.pop() if scales else 1_000_000,
        )

    def exact_in_float(self) -> bool:
        """Whether every price sum and size converts to float64 exactly, which the kernel's divisions rely on."""
        columns = (self.bid_price, self.ask_price, self.bid_qty, self.ask_qty)
        return all(not len(c) or (int(c.min()) > -_EXACT_FLOAT_INT and int(c.max()) < _EXACT_FLOAT_INT) for c in columns)


_POSITION, _LAST_BID, _HAS_BID, _LAST_ASK, _HAS_ASK = 0, 1, 2, 3, 4
_TICKS, _SPREAD_BLOCKED, _POSITION_BLOCKED, _WIDENED, _POSTED = 5, 6, 7, 8, 9
_SIMPLE, _R47_MINIMAL = 0, 1


@njit(cache=True, nogil=True)
def _r47_minimal_prices(
    position: int,
    skew_tenths: int,
    widen_ticks: int,
    use_imbalance: int,
    threshold: float,
    bid: int,
    ask: int,
    bid_qty: int,
    ask_qty: int,
    scale: int,
) -> tuple[int, int, bool]:
    """Quote prices of the C33, C60 and C63 makers, and whether the queue imbalance widened one (C60 only)."""
    widen_bid = widen_ask = 0
    total = bid_qty + ask_qty
    if use_imbalance and total > 0:
        imbalance = (bid_qty - ask_qty) / total
        if imbalance > threshold:
            widen_ask = widen_ticks
        elif imbalance < -threshold:
            widen_bid = widen_ticks
    skew = (position * skew_tenths * scale) // 10
    return bid - skew - widen_bid * scale, ask - skew + widen_ask * scale, widen_bid != 0 or widen_ask != 0


@njit(cache=True, nogil=True)
def _day_kernel(
    code: int,
    state: IntArray,
    params: IntArray,
    threshold: float,
    ts: IntArray,
    is_trade: NDArray[np.bool_],
    bid_price: IntArray,
    ask_price: IntArray,
    bid_qty: IntArray,
    ask_qty: IntArray,
    trade_price: IntArray,
    trade_volume: IntArray,
    scale: int,
    queue_fraction: float,
    place_ns: int,
    fills: IntArray,
) -> tuple[int, int, int]:
    """Returns ``(number of fills, position, last well-formed mid)``.

    Orders are two slots, buy and sell. A latency-queue entry is ``(activation, side, price, queue)``; entries
    apply in the order they were queued, and ``next_due`` only skips scans that would apply nothing.
    None of the listed strategies cancels, so the queue holds placements only. Strategy state lives in locals and
    helpers take scalars: an array handed to a helper costs an atomic reference count per event.
    """
    spread_min, max_position, skew_tenths, widen_ticks, use_imbalance = params
    held, last_bid, has_bid, last_ask, has_ask = state[0], state[1], state[2], state[3], state[4]
    ticks, spread_blocked, position_blocked, widened, posted = state[5], state[6], state[7], state[8], state[9]
    live = np.zeros(2, dtype=np.bool_)
    price = np.zeros(2, dtype=np.int64)
    queue = np.zeros(2, dtype=np.int64)
    pending = np.zeros((64, 4), dtype=np.int64)
    n_pending = 0
    never = np.iinfo(np.int64).max
    next_due = never
    n_fills = position = last_mid = 0
    bid = ask = 0
    for i in range(ts.shape[0]):
        now = ts[i]
        if now >= next_due:
            left = 0
            next_due = never
            for k in range(n_pending):
                if pending[k, 0] <= now:
                    slot = pending[k, 1]
                    live[slot], price[slot], queue[slot] = True, pending[k, 2], pending[k, 3]
                else:
                    for field in range(4):
                        pending[left, field] = pending[k, field]
                    next_due = min(next_due, pending[left, 0])
                    left += 1
            n_pending = left

        if not is_trade[i]:
            bid, ask = bid_price[i], ask_price[i]
            if ask <= bid:
                continue
            last_mid = (bid + ask) // 2
            if live[_BUY] and price[_BUY] != bid:
                live[_BUY] = False
            if live[_SELL] and price[_SELL] != ask:
                live[_SELL] = False

            wide = ask - bid >= spread_min * scale
            if code == _SIMPLE:
                if not wide:
                    continue
                buy_price, sell_price = bid, ask
                post_buy = held < max_position
                post_sell = held > -max_position
            else:
                ticks += 1
                if bid <= 0 or ask <= 0:
                    continue
                if not wide:
                    spread_blocked += 1
                    continue
                buy_price, sell_price, moved_out = _r47_minimal_prices(
                    held, skew_tenths, widen_ticks, use_imbalance, threshold, bid, ask, bid_qty[i], ask_qty[i], scale
                )
                widened += moved_out
                post_buy = held < max_position and not (has_bid and buy_price == last_bid)
                position_blocked += held >= max_position
                post_sell = held > -max_position and not (has_ask and sell_price == last_ask)
                if post_buy:
                    last_bid, has_bid = buy_price, 1
                    posted += 1
                if post_sell:
                    last_ask, has_ask = sell_price, 1
                    posted += 1

            for slot in range(2):
                if not (post_buy if slot == _BUY else post_sell):
                    continue
                quote = buy_price if slot == _BUY else sell_price
                ahead = max(1, int((bid_qty[i] if slot == _BUY else ask_qty[i]) * queue_fraction))
                if place_ns == 0:
                    live[slot], price[slot], queue[slot] = True, quote, ahead
                    continue
                if n_pending == pending.shape[0]:
                    grown = np.zeros((2 * n_pending, 4), dtype=np.int64)
                    grown[:n_pending] = pending
                    pending = grown
                pending[n_pending, 0], pending[n_pending, 1] = now + place_ns, slot
                pending[n_pending, 2], pending[n_pending, 3] = quote, ahead
                n_pending += 1
                next_due = min(next_due, now + place_ns)
            continue

        for slot in range(2):
            if not live[slot]:
                continue
            crossed = trade_price[i] <= price[slot] if slot == _BUY else trade_price[i] >= price[slot]
            if crossed:
                queue[slot] -= trade_volume[i]
            if queue[slot] > 0:
                continue
            fills[n_fills, 0], fills[n_fills, 1] = slot, price[slot]
            fills[n_fills, 2], fills[n_fills, 3] = bid, ask
            n_fills += 1
            live[slot] = False
            step = 1 if slot == _BUY else -1
            position += step
            held += step
            if slot == _BUY:
                has_bid = 0
            else:
                has_ask = 0
    state[0], state[1], state[2], state[3], state[4] = held, last_bid, has_bid, last_ask, has_ask
    state[5], state[6], state[7], state[8], state[9] = ticks, spread_blocked, position_blocked, widened, posted
    return n_fills, position, last_mid


@dataclass(frozen=True, slots=True)
class _Compiled:
    code: int
    params: IntArray
    threshold: float
    state: IntArray
    store: Callable[[IntArray], None]


def _whole(*values: Any) -> IntArray | None:
    """Parameters as int64, or ``None`` when one is not a whole number the Python loop would compare as given."""
    if not all(isinstance(v, int) for v in values):
        return None
    return np.array(values, dtype=np.int64)


def _simple(strategy: Any) -> _Compiled | None:
    params = _whole(strategy._spread_threshold, strategy._max_pos, 0, 0, 0)
    if params is None:
        return None
    state = np.zeros(10, dtype=np.int64)
    state[_POSITION] = strategy._position

    def _store(after: IntArray) -> None:
        strategy._position = int(after[_POSITION])

    return _Compiled(_SIMPLE, params, 0.0, state, _store)


_COUNTERS = (
    (_TICKS, "_tick_count"),
    (_SPREAD_BLOCKED, "_spread_blocked"),
    (_POSITION_BLOCKED, "_max_pos_blocked"),
    (_WIDENED, "_qi_widen_events"),
    (_POSTED, "_quotes_posted"),
)


def _r47_minimal(strategy: Any) -> _Compiled | None:
    p = strategy.params
    use_imbalance = hasattr(strategy, "_compute_qi_skew") and bool(p.enable_qi_layer)
    widen = p.qi_skew_widen_ticks if use_imbalance else 0
    params = _whole(p.spread_threshold_pts, p.max_pos, p.inventory_skew_tenths, widen, int(use_imbalance))
    if params is None:
        return None
    state = np.zeros(10, dtype=np.int64)
    state[_POSITION] = strategy._position
    for value, flag, name in ((_LAST_BID, _HAS_BID, "_last_bid"), (_LAST_ASK, _HAS_ASK, "_last_ask")):
        quoted = getattr(strategy, name)
        if quoted is not None:
            state[value], state[flag] = quoted, 1
    counters = tuple((slot, name) for slot, name in _COUNTERS if hasattr(strategy, name))
    for slot, name in counters:
        state[slot] = getattr(strategy, name)

    def _store(after: IntArray) -> None:
        strategy._position = int(after[_POSITION])
        strategy._last_bid = int(after[_LAST_BID]) if after[_HAS_BID] else None
        strategy._last_ask = int(after[_LAST_ASK]) if after[_HAS_ASK] else None
        for slot, name in counters:
            setattr(strategy, name, int(after[slot]))

    return _Compiled(_R47_MINIMAL, params, float(getattr(p, "qi_skew_threshold", 0.0)), state, _store)


_STRATEGIES: dict[tuple[str, str], Callable[[Any], _Compiled | None]] = {
    ("research.backtest.maker_engine", "SimpleMakerStrategy"): _simple,
    ("research.alphas.c33_txfd6_solo_passive_maker.impl", "TxfD6SoloMaker"): _r47_minimal,
    ("research.alphas.c60_tmfd6_r47_minimal_inst_rt.impl", "TmfD6SoloMakerMinimal"): _r47_minimal,
    ("research.alphas.c63_txfd6_r47_tight_spread.impl", "TxfD6R47TightSpreadMaker"): _r47_minimal,
}


def compiled_form(strategy: Any) -> _Compiled | None:
    """The kernel of exactly this class. A subclass may override ``on_tick``, so it has none."""
    kind = type(strategy)
    build = _STRATEGIES.get((kind.__module__, kind.__qualname__))
    return build(strategy) if build is not None else None


def _literal_queue_fraction(fill_model: Any) -> float | None:
    if type(fill_model) is not QueueDepletionFill or fill_model._q_hat_table is not None:
        return None
    return float(fill_model.queue_fraction)


def run_sweep(
    strategies: Sequence[Any], events: EventColumns, fill_model: Any, *, place_ns: int, threads: int
) -> list[tuple[list[dict], int, int]]:
    """:func:`run_day` for many independent strategies on one segment, in order; the kernel runs without the GIL.

    Raises ``ValueError`` when a strategy has no compiled form: a sweep must not mix in a slow or missing trial.
    """

    def _one(strategy: Any) -> tuple[list[dict], int, int]:
        done = run_day(strategy, events, fill_model, place_ns=place_ns)
        if done is None:
            raise ValueError(f"{type(strategy).__qualname__} has no compiled form for this fill model and data")
        return done

    if len({id(s) for s in strategies}) != len(strategies):
        raise ValueError("a sweep needs one strategy object per trial; trials would share position state")
    with ThreadPoolExecutor(max_workers=threads) as pool:
        return list(pool.map(_one, strategies))


def run_day(
    strategy: Any, events: Any, fill_model: Any, *, place_ns: int
) -> tuple[list[dict], int, int] | None:
    """``(fills, position, last mid)`` of one segment, or ``None`` when only the Python loop can run it."""
    compiled = compiled_form(strategy)
    fraction = _literal_queue_fraction(fill_model)
    if compiled is None or fraction is None or not isinstance(events, EventColumns) or not events.exact_in_float():
        return None
    trades = int(np.count_nonzero(events.is_trade))
    raw: IntArray = np.empty((2 * trades, 4), dtype=np.int64)
    n_fills, position, last_mid = _day_kernel(
        compiled.code, compiled.state, compiled.params, compiled.threshold,
        events.exch_ts, events.is_trade, events.bid_price, events.ask_price, events.bid_qty, events.ask_qty,
        events.trade_price, events.trade_volume, events.scale, fraction, place_ns, raw,
    )
    compiled.store(compiled.state)
    scale = events.scale
    fills = [
        {
            "side": _SIDES[slot],
            "price": price,
            "mid": (bid + ask) / (2 * scale) if bid > 0 else 0,
            "spread_pts": (ask - bid) // scale if bid > 0 else 0,
        }
        for slot, price, bid, ask in raw[:n_fills].tolist()
    ]
    return fills, position, last_mid
