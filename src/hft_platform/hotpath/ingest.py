"""Broker-thread side of the hot path: turn an SDK quote into one packed slot.

This runs on the broker callback thread, before the measured boundary. It
reproduces the scaling and timestamp rules of MarketDataNormalizer exactly
(int(round(float(price) * scale)), non-positive levels dropped, future
timestamps clamped) so the kernel sees the same integers the Python path
does. One struct pack plus one compiled commit per event; no allocation
beyond the argument tuple.

The ring is single-producer and SDK callbacks arrive on several threads, so
every commit holds the packer's lock; use one QuotePacker per event ring.
"""

from __future__ import annotations

import struct
import threading
from dataclasses import dataclass, field
from typing import Any, Sequence

from hft_platform.core import timebase
from hft_platform.feed_adapter.normalizer import _TS_MAX_LAG_NS, _clamp_future_ts
from hft_platform.hotpath.layout import EVENT_WIDTH, KIND_BIDASK, KIND_TICK, MAX_LEVELS
from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_commit

_ROW = struct.Struct(f"<{EVENT_WIDTH}q")
_ZERO_LEVELS = (0,) * MAX_LEVELS


@dataclass(slots=True)
class IngestCounters:
    pushed: int = 0
    ring_full: int = 0
    unknown_symbol: int = 0
    too_many_levels: int = 0
    bad_price: int = 0


@dataclass(slots=True)
class QuotePacker:
    ring: SpscRing
    symbol_ids: dict[str, int]
    scales: Sequence[int]
    counters: IngestCounters = field(default_factory=IngestCounters)
    lock: threading.Lock = field(default_factory=threading.Lock)
    _view: memoryview = field(init=False)

    def __post_init__(self) -> None:
        if self.ring.width != EVENT_WIDTH:
            raise ValueError(f"event ring width must be {EVENT_WIDTH}, got {self.ring.width}")
        self._view = memoryview(self.ring.slots).cast("B")

    def _scale_side(self, prices: Any, volumes: Any, scale: int) -> tuple[int, tuple, tuple] | None:
        px: list[int] = []
        qty: list[int] = []
        for raw_price, volume in zip(prices, volumes, strict=False):
            price = float(raw_price)
            if price > 0:
                px.append(int(round(price * scale)))
                qty.append(int(volume))
        n = len(px)
        if n > MAX_LEVELS:
            return None
        pad = MAX_LEVELS - n
        return n, tuple(px) + _ZERO_LEVELS[:pad], tuple(qty) + _ZERO_LEVELS[:pad]

    def _sync_ts(self, ts_val: Any, symbol: str, topic: str) -> tuple[int, int]:
        exch_ts = timebase.coerce_ns(ts_val)
        local_ts = timebase.now_ns()
        if exch_ts:
            exch_ts = _clamp_future_ts(exch_ts, local_ts, topic, symbol)
            if local_ts < exch_ts:
                local_ts = exch_ts
            elif _TS_MAX_LAG_NS and local_ts - exch_ts > _TS_MAX_LAG_NS:
                local_ts = exch_ts + _TS_MAX_LAG_NS
        return exch_ts, local_ts

    def _commit(self, values: tuple) -> bool:
        ring = self.ring
        with self.lock:
            head = ring_claim(ring.cursors, ring.mask)
            if head < 0:
                self.counters.ring_full += 1
                return False
            _ROW.pack_into(self._view, (head & ring.mask) * _ROW.size, *values)
            ring_commit(ring.slots, ring.cursors, ring.mask, head)
            self.counters.pushed += 1
        return True

    def push_bidask(self, symbol: str, ts_val: Any, bid_px: Any, bid_qty: Any, ask_px: Any, ask_qty: Any) -> bool:
        sym = self.symbol_ids.get(symbol)
        if sym is None:
            self.counters.unknown_symbol += 1
            return False
        scale = self.scales[sym]
        bids = self._scale_side(bid_px or (), bid_qty or (), scale)
        asks = self._scale_side(ask_px or (), ask_qty or (), scale)
        if bids is None or asks is None:
            self.counters.too_many_levels += 1
            return False
        exch_ts, local_ts = self._sync_ts(ts_val, symbol, "bidask")
        values = (
            0,
            KIND_BIDASK,
            sym,
            exch_ts,
            0,
            bids[0],
            asks[0],
            *bids[1],
            *bids[2],
            *asks[1],
            *asks[2],
            0,
            0,
            local_ts,
            0,
            0,
        )
        return self._commit(values)

    def push_tick(self, symbol: str, ts_val: Any, close: Any, volume: Any) -> bool:
        sym = self.symbol_ids.get(symbol)
        if sym is None:
            self.counters.unknown_symbol += 1
            return False
        price = int(round(float(close) * self.scales[sym])) if close is not None else 0
        if price <= 0:
            self.counters.bad_price += 1
            return False
        vol = int(volume) if volume is not None else 0
        exch_ts, local_ts = self._sync_ts(ts_val, symbol, "tick")
        values = (
            0,
            KIND_TICK,
            sym,
            exch_ts,
            0,
            0,
            0,
            *_ZERO_LEVELS,
            *_ZERO_LEVELS,
            *_ZERO_LEVELS,
            *_ZERO_LEVELS,
            price,
            vol,
            local_ts,
            0,
            0,
        )
        return self._commit(values)

    def push_payload(self, payload: Any) -> bool:
        symbol = getattr(payload, "code", None) or getattr(payload, "Code", None)
        if not symbol:
            self.counters.unknown_symbol += 1
            return False
        ts = getattr(payload, "ts", None)
        ts_val = ts if ts is not None else getattr(payload, "datetime", None)
        bid_px = getattr(payload, "bid_price", None)
        if bid_px is not None or getattr(payload, "ask_price", None) is not None:
            return self.push_bidask(
                symbol,
                ts_val,
                bid_px,
                getattr(payload, "bid_volume", None),
                getattr(payload, "ask_price", None),
                getattr(payload, "ask_volume", None),
            )
        close = getattr(payload, "close", None)
        vol = getattr(payload, "volume", None)
        return self.push_tick(symbol, ts_val, close, vol)
