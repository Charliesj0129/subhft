"""Broker-thread side of the hot path: turn an SDK quote into one packed slot.

This runs on the broker callback thread, before the measured boundary. It
reproduces the scaling and timestamp rules of MarketDataNormalizer exactly
(int(round(float(price) * scale)), non-positive levels dropped, future
timestamps clamped) so the kernel sees the same integers the Python path
does. One struct pack plus one compiled commit per event; book scaling uses
bounded callback-local lists without sharing mutable buffers across producers.

The ring is single-producer and SDK callbacks arrive on several threads, so
every commit holds the ring's producer lock, which is shared by every
packer writing to that ring.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Any, Sequence

from numba import njit

from hft_platform.core import timebase
from hft_platform.feed_adapter.normalizer import (
    _MAX_EVENT_INT,
    _TS_MAX_LAG_NS,
    _clamp_future_ts,
    _extract_ts_ns,
    _nonnegative_quantity,
)
from hft_platform.hotpath._intrinsics import store_release
from hft_platform.hotpath.layout import (
    EV_CB_TSC,
    EV_LOCAL_TS,
    EV_SOURCE_SEQ,
    EVENT_WIDTH,
    KIND_BIDASK,
    KIND_TICK,
    MAX_LEVELS,
)
from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_commit
from hft_platform.hotpath.risk import K_INGRESS_FAULT

_ROW = struct.Struct(f"<{EVENT_WIDTH}q")
_SOURCE_SEQ = struct.Struct("<q")
_ZERO_LEVELS = (0,) * MAX_LEVELS
_TRAILING_ZEROS = (0,) * (EVENT_WIDTH - EV_CB_TSC - 1)


@njit(cache=True, nogil=True)
def latch_ingress_fault(control):
    store_release(control, K_INGRESS_FAULT, 1)


def quote_symbol(payload: Any) -> str | None:
    if isinstance(payload, dict):
        return payload.get("code") or payload.get("Code")
    return getattr(payload, "code", None) or getattr(payload, "Code", None)


def extract_quote_payload(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if len(args) == 2 and not kwargs and not isinstance(args[1], dict) and quote_symbol(args[1]):
        return args[1]
    if len(args) == 1 and not kwargs and not isinstance(args[0], dict) and quote_symbol(args[0]):
        return args[0]
    for key in ("quote", "tick", "bidask", "data", "msg"):
        payload = kwargs.get(key)
        if quote_symbol(payload):
            return payload
    for payload in reversed(args):
        if isinstance(payload, dict):
            for key in ("tick", "bidask", "data", "quote"):
                nested = payload.get(key)
                if quote_symbol(nested):
                    return nested
        if quote_symbol(payload):
            return payload
    return None


if EV_CB_TSC != EV_LOCAL_TS + 1:
    raise ImportError("QuotePacker packs EV_CB_TSC right after EV_LOCAL_TS")


@dataclass(slots=True)
class IngestCounters:
    pushed: int = 0
    ring_full: int = 0
    unknown_symbol: int = 0
    too_many_levels: int = 0
    bad_price: int = 0
    invalid_input: int = 0


@dataclass(slots=True)
class QuotePacker:
    ring: SpscRing
    symbol_ids: dict[str, int]
    scales: Sequence[int]
    counters: IngestCounters = field(default_factory=IngestCounters)
    control: Any = None
    _view: memoryview = field(init=False)
    _tap_seq: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        if self.ring.width != EVENT_WIDTH:
            raise ValueError(f"event ring width must be {EVENT_WIDTH}, got {self.ring.width}")
        self._view = memoryview(self.ring.slots).cast("B")

    def _fault(self) -> None:
        if self.control is not None:
            latch_ingress_fault(self.control)

    def _scale_side(self, prices: Any, volumes: Any, scale: int) -> tuple[int, list[int], list[int]] | None:
        px = [0] * MAX_LEVELS
        qty = [0] * MAX_LEVELS
        n = 0
        for raw_price, volume in zip(prices, volumes, strict=True):
            price = float(raw_price)
            if not math.isfinite(price):
                raise ValueError("non-finite book price")
            if price > 0:
                scaled_price = int(round(price * scale))
                if scaled_price <= 0 or scaled_price > _MAX_EVENT_INT:
                    raise ValueError("book price outside int64 range")
                quantity = _nonnegative_quantity(volume)
                if n < MAX_LEVELS:
                    px[n] = scaled_price
                    qty[n] = quantity
                n += 1
        if n > MAX_LEVELS:
            return None
        return n, px, qty

    def _sync_ts(self, ts_val: Any, symbol: str, topic: str) -> tuple[int, int]:
        exch_ts = _extract_ts_ns(ts_val)
        local_ts = timebase.now_ns()
        if exch_ts:
            exch_ts = _clamp_future_ts(exch_ts, local_ts, topic, symbol)
            if local_ts < exch_ts:
                local_ts = exch_ts
            elif _TS_MAX_LAG_NS and local_ts - exch_ts > _TS_MAX_LAG_NS:
                local_ts = exch_ts + _TS_MAX_LAG_NS
        return exch_ts, local_ts

    def _commit(self, values: tuple) -> int:
        """Publish one packed row and return its tap sequence, or 0 when the ring refused it.

        The sequence is written into the row's EV_SOURCE_SEQ column before the commit makes the row
        visible to the kernel. It advances only for a committed row, so a refused push consumes no number.
        """
        ring = self.ring
        with ring.producer_lock:
            head = ring_claim(ring.cursors, ring.mask)
            if head < 0:
                self.counters.ring_full += 1
                if self.control is not None:
                    latch_ingress_fault(self.control)
                return 0
            base = (head & ring.mask) * _ROW.size
            _ROW.pack_into(self._view, base, *values)
            seq = self._tap_seq + 1
            _SOURCE_SEQ.pack_into(self._view, base + EV_SOURCE_SEQ * _SOURCE_SEQ.size, seq)
            ring_commit(ring.slots, ring.cursors, ring.mask, head)
            self._tap_seq = seq
            self.counters.pushed += 1
        return seq

    def push_bidask(
        self,
        symbol: str,
        ts_val: Any,
        bid_px: Any,
        bid_qty: Any,
        ask_px: Any,
        ask_qty: Any,
        cb_tsc: int = 0,
    ) -> int:
        """Pack one BidAsk; cb_tsc is the broker callback's raw TSC stamp (EV_CB_TSC), 0 = unstamped.

        Returns the row's tap sequence (positive), or 0 when the quote was refused.
        """
        sym = self.symbol_ids.get(symbol)
        if sym is None:
            self.counters.unknown_symbol += 1
            return 0
        scale = self.scales[sym]
        try:
            bids = self._scale_side(bid_px or (), bid_qty or (), scale)
            asks = self._scale_side(ask_px or (), ask_qty or (), scale)
        except (TypeError, ValueError, OverflowError):
            self.counters.invalid_input += 1
            self._fault()
            return 0
        if bids is None or asks is None:
            self.counters.too_many_levels += 1
            self._fault()
            return 0
        try:
            exch_ts, local_ts = self._sync_ts(ts_val, symbol, "bidask")
        except ValueError:
            self.counters.invalid_input += 1
            self._fault()
            return 0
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
            cb_tsc,
            *_TRAILING_ZEROS,
        )
        return self._commit(values)

    def push_tick(self, symbol: str, ts_val: Any, close: Any, volume: Any, cb_tsc: int = 0) -> int:
        """Pack one Tick; cb_tsc is the broker callback's raw TSC stamp (EV_CB_TSC), 0 = unstamped.

        Returns the row's tap sequence (positive), or 0 when the quote was refused.
        """
        sym = self.symbol_ids.get(symbol)
        if sym is None:
            self.counters.unknown_symbol += 1
            return 0
        try:
            price = int(round(float(close) * self.scales[sym])) if close is not None else 0
            vol = _nonnegative_quantity(volume) if volume is not None else 0
            if price > _MAX_EVENT_INT:
                raise ValueError("tick price outside int64 range")
        except (TypeError, ValueError, OverflowError):
            self.counters.invalid_input += 1
            self._fault()
            return 0
        if price <= 0:
            self.counters.bad_price += 1
            self._fault()
            return 0
        try:
            exch_ts, local_ts = self._sync_ts(ts_val, symbol, "tick")
        except ValueError:
            self.counters.invalid_input += 1
            self._fault()
            return 0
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
            cb_tsc,
            *_TRAILING_ZEROS,
        )
        return self._commit(values)

    def push_payload(self, payload: Any, cb_tsc: int = 0) -> int:
        """Pack an SDK quote object; cb_tsc is the broker callback's raw TSC stamp, 0 = unstamped.

        Returns the row's tap sequence (positive), or 0 when the quote was refused.
        """
        if isinstance(payload, dict):
            symbol = payload.get("code") or payload.get("Code")
            ts = payload.get("ts")
            ts_val = ts if ts is not None else payload.get("datetime")
            if "bid_price" in payload or "ask_price" in payload:
                return self.push_bidask(
                    symbol,
                    ts_val,
                    payload.get("bid_price"),
                    payload.get("bid_volume"),
                    payload.get("ask_price"),
                    payload.get("ask_volume"),
                    cb_tsc,
                )
            return self.push_tick(symbol, ts_val, payload.get("close"), payload.get("volume"), cb_tsc)
        symbol = getattr(payload, "code", None) or getattr(payload, "Code", None)
        if not symbol:
            self.counters.unknown_symbol += 1
            return 0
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
                cb_tsc,
            )
        close = getattr(payload, "close", None)
        vol = getattr(payload, "volume", None)
        return self.push_tick(symbol, ts_val, close, vol, cb_tsc)
