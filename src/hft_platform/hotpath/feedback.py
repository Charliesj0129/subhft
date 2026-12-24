"""Ordered normalized ingress and execution feedback for the P3 control path."""

from __future__ import annotations

from typing import Any

import numpy as np

from hft_platform.events import BidAskEvent, TickEvent
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.lob import lob_apply, new_books
from hft_platform.hotpath.ring import ring_claim, ring_commit


class OrderedIngress:
    """Serialize books and their subsequent Python feedback on the same bounded ring."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.closed = False
        self.books, self.imb = new_books(len(engine.symbol_ids))
        self._snapshot = np.zeros(L.EVENT_WIDTH, dtype=np.int64)

    def feedback(self, kind: int, symbol: str, **values: int) -> bool:
        if self.closed:
            return False
        s = self.engine.symbol_ids.get(symbol)
        if s is None:
            return False
        ring = self.engine.events
        with ring.producer_lock:
            return self.engine.push_feedback(kind, s, after_event=ring.head(), **values)

    def close(self) -> None:
        with self.engine.events.producer_lock:
            self.closed = True

    def market(self, event: Any, *, publish: bool = True) -> bool:
        if self.closed:
            return False
        s = self.engine.symbol_ids.get(event.symbol)
        if s is None:
            return False
        book = isinstance(event, BidAskEvent)
        if not book and not isinstance(event, TickEvent):
            return False
        if book and (len(event.bids) > L.MAX_LEVELS or len(event.asks) > L.MAX_LEVELS):
            return False
        ring = self.engine.events
        with ring.producer_lock:
            row = self._snapshot
            row.fill(0)
            row[L.EV_KIND] = L.KIND_BIDASK if book else L.KIND_TICK
            row[L.EV_SYM] = s
            row[L.EV_EXCH_TS] = event.meta.source_ts
            row[L.EV_LOCAL_TS] = event.meta.local_ts
            row[L.EV_SOURCE_SEQ] = event.meta.seq
            if book:
                row[L.EV_N_BID] = len(event.bids)
                row[L.EV_N_ASK] = len(event.asks)
                for i, level in enumerate(event.bids):
                    row[L.EV_BID_PX + i] = int(level[0])
                    row[L.EV_BID_QTY + i] = int(level[1])
                for i, level in enumerate(event.asks):
                    row[L.EV_ASK_PX + i] = int(level[0])
                    row[L.EV_ASK_QTY + i] = int(level[1])
            else:
                row[L.EV_LAST_PX] = event.price
                row[L.EV_LAST_QTY] = event.volume
                row[L.EV_N_BID] = int(event.trade_direction)
                row[L.EV_N_ASK] = 1
            lob_apply(self.books, self.imb, row)
            if publish:
                head = ring_claim(ring.cursors, ring.mask)
                if head < 0:
                    return False
                ring.slots[head & ring.mask] = row
                ring_commit(ring.slots, ring.cursors, ring.mask, head)
        return True
