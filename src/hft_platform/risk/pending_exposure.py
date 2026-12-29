"""Single-owner pending exposure and position-application journal.

All methods run synchronously on one event-loop owner. Persist each returned
record in sequence before publishing an order, changing PositionStore, releasing
exposure, acknowledging an event, or acting on a resolution. Do not process
another event or permit an external action until the preceding record is durable.
Persist mark_sent before dispatch. An exception's
``record`` must also be persisted before processing further events. Stop all
external actions if persistence fails. In particular, persist begin_apply before
calling PositionStore and persist finish_apply before acknowledging a fill.
If a fill cannot be recorded, retain its source event and do not acknowledge it
until reconciled; a capacity fault record does not contain the fill identity.

Replay requires an ordered complete durable prefix and the same capacities.
Cold replay reproduces successful transitions without the owner cleanup budget.
Capacity cleanup budgets count terminal orders plus their
owned deals and aliases. If the oldest eligible order exceeds the remaining
budget, refuse promptly and journal completed evictions; cancels and terminal
reports never depend on cleanup capacity.
Use capture() on the owner loop and serialize() on a worker process; capture() copies only
immutable values, so the worker shares no mutable object with the ledger.
Checkpoint data must be stored atomically at its durable sequence boundary,
alongside a consistent external PositionStore and source-event checkpoint.
The checksum detects corruption; checkpoint contents must come from a trusted
source. Recovery still requires broker reconciliation before admitting orders.
An unfinished begin remains frozen and needs explicit incident resolution.
Initial account and strategy positions must come from a complete trusted
reconciliation; this module cannot establish snapshot completeness. An admission
record contains its issued order_id and must be durable before dispatch. Aliases
are unique within a trade date. Reclaimed aliases are retained in a FIFO window
of 100,000 by default; an unknown alias requires reconciliation. A late duplicate
deal of a reclaimed order freezes its symbol as an orphan; resolve_reclaimed_orphan
clears exactly that incident when given the original order identity, deal and quantity.
"""

import asyncio
import json
import os
import threading
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator, MutableMapping
from dataclasses import dataclass, field, fields
from hashlib import sha256
from itertools import chain, islice
from typing import Any, NoReturn, cast

OrderScope = tuple[str, str, str, str]
OrderKey = tuple[str, str, str, str, int]
Scope = tuple[str | None, str | None]
MAX_QTY = (1 << 63) - 1
RECLAIM_BUDGET = 32
SERIALIZE_CHUNK = 64
HANDOFF_CHUNK = 128
FIFO_CHUNK = 1024
RELEASE_CHUNK = 128
RELEASE_EXPAND_DEPTH = 2
_TUPLE_MARKERS = tuple((size,) for size in range(FIFO_CHUNK + 1))


class _CheckpointMap[K, V](MutableMapping[K, V]):
    """Keep immutable, insertion-ordered chunks ready for an owner-loop handoff.

    A write rebuilds at most SERIALIZE_CHUNK entries. A capture copies only chunk
    references, including after arbitrarily many deletes and reinsertions.
    """

    __slots__ = ("_data", "_locations", "_chunks", "_frozen", "_tail")

    def __init__(self, items: Iterable[tuple[K, V]] = ()) -> None:
        self._data: dict[K, V] = {}
        self._locations: dict[K, int] = {}
        self._chunks: dict[int, dict[K, tuple[K, V]]] = {}
        self._frozen: dict[int, tuple[tuple[K, V], ...]] = {}
        self._tail = 0
        for key, value in items:
            self[key] = value

    def __getitem__(self, key: K) -> V:
        return self._data[key]

    def __iter__(self) -> Iterator[K]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __setitem__(self, key: K, value: V) -> None:
        if key in self:
            number = self._locations[key]
        else:
            number = self._tail
            if number not in self._chunks or len(self._chunks[number]) >= SERIALIZE_CHUNK:
                self._tail += 1
                number = self._tail
                self._chunks[number] = {}
            self._locations[key] = number
        self._data[key] = value
        chunk = self._chunks[number]
        chunk[key] = (key, value)
        self._frozen[number] = tuple(chunk.values())

    def __delitem__(self, key: K) -> None:
        del self._data[key]
        number = self._locations.pop(key)
        chunk = self._chunks[number]
        del chunk[key]
        if chunk:
            self._frozen[number] = tuple(chunk.values())
        else:
            del self._chunks[number]
            del self._frozen[number]

    def copy(self) -> dict[K, V]:
        return self._data.copy()

    def frozen(self) -> tuple[tuple[tuple[K, V], ...], ...]:
        return tuple(self._frozen.values())


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class ExposureError(Exception):
    def __init__(self, message: str, record: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.record = record


class ExposureLimitError(ExposureError):
    pass


@dataclass(slots=True)
class Order:
    q: int
    w: int
    u: int = 0
    a: int = 0
    c: int = 0
    d: int = 0
    state: str = "reserved"
    amend_old: int = 0
    amend_target: int = 0
    amend_id: int = 0
    deals: list[str] = field(default_factory=list)
    aliases: list[tuple[str, str]] = field(default_factory=list)
    unresolved_orphans: int = 0


@dataclass(slots=True)
class Deal:
    key: OrderKey
    qty: int
    state: str = "observed"
    incident: int = 0


_ORDER_FIELDS = tuple(item.name for item in fields(Order))
_DEAL_FIELDS = tuple(item.name for item in fields(Deal))


def _freeze_order(order: Order) -> tuple[Any, ...]:
    return (
        order.q,
        order.w,
        order.u,
        order.a,
        order.c,
        order.d,
        order.state,
        order.amend_old,
        order.amend_target,
        order.amend_id,
        tuple(order.deals),
        tuple(order.aliases),
        order.unresolved_orphans,
    )


def _freeze_deal(deal: Deal) -> tuple[Any, ...]:
    return (deal.key, deal.qty, deal.state, deal.incident)


def _order_row(item: tuple[OrderKey, tuple[Any, ...]]) -> list[Any]:
    return [item[0], dict(zip(_ORDER_FIELDS, item[1], strict=True))]


def _deal_row(item: tuple[str, tuple[Any, ...]]) -> list[Any]:
    return [item[0], dict(zip(_DEAL_FIELDS, item[1], strict=True))]


def _handoff_values(value: Any) -> Generator[Any, None, None]:
    """Walk the fixed ledger tuple layout without allocating a generator per value."""
    parents: list[Any] = [None] * 16
    offsets = [0] * 16
    depth = 0
    while True:
        if isinstance(value, tuple):
            size = len(value)
            yield _TUPLE_MARKERS[size] if size < len(_TUPLE_MARKERS) else (size,)
            if size:
                parents[depth] = value
                offsets[depth] = 1
                depth += 1
                value = value[0]
                continue
        else:
            yield value
        while depth:
            parent = parents[depth - 1]
            index = offsets[depth - 1]
            if index < len(parent):
                offsets[depth - 1] = index + 1
                value = parent[index]
                break
            depth -= 1
            parents[depth] = None
        else:
            return


def _restore_values(values: Iterator[Any]) -> Any:
    value = next(values)
    if isinstance(value, tuple):
        if len(value) != 1 or type(value[0]) is not int or value[0] < 0:
            raise ExposureError("invalid checkpoint handoff")
        return tuple(_restore_values(values) for _ in range(value[0]))
    if value is not None and type(value) not in (str, int, bool):
        raise ExposureError("invalid checkpoint handoff")
    return value


class _Disposal:
    """Drop a replaced capture in bounded steps on the owner loop.

    Releasing the last reference to a large immutable capture frees every nested tuple in one
    uninterruptible call. Holding the levels in mutable lists lets each loop callback free at
    most RELEASE_CHUNK rows: fields and chunks are unpacked, rows are dropped.
    """

    __slots__ = ("_loop", "_levels")

    def __init__(self, loop: Any, values: tuple[Any, ...]) -> None:
        self._loop = loop
        self._levels: list[list[Any]] = [list(values)]

    def step(self) -> None:
        levels = self._levels
        budget = RELEASE_CHUNK
        while levels and budget:
            level = levels[-1]
            if not level:
                levels.pop()
                continue
            row = level.pop()
            budget -= 1
            if len(levels) <= RELEASE_EXPAND_DEPTH and type(row) is tuple:
                levels.append(list(row))
            del row
        if levels:
            self._loop.call_soon(self.step)


def _release(values: tuple[Any, ...]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.call_soon(_Disposal(loop, values).step)


class _PacketStream:
    """Iterator over handoff packets that owns its capture and releases it in bounded steps.

    Exhausting, closing, or abandoning the stream hands the captured rows to the running event
    loop, which frees them over several callbacks. Off a loop the rows are dropped immediately.
    """

    __slots__ = ("_values", "_source")

    def __init__(self, values: tuple[Any, ...]) -> None:
        self._values: tuple[Any, ...] | None = values
        self._source: Generator[Any, None, None] | None = _handoff_values(values)

    def __iter__(self) -> "_PacketStream":
        return self

    def __next__(self) -> tuple[Any, ...]:
        source = self._source
        if source is not None:
            packet = tuple(islice(source, HANDOFF_CHUNK))
            if packet:
                return packet
            self.close()
        raise StopIteration

    def close(self) -> None:
        values, self._values = self._values, None
        source, self._source = self._source, None
        if source is not None:
            source.close()
        if values is not None:
            _release(values)

    def __del__(self) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class LedgerCapture:
    """Immutable checkpoint input produced by PendingExposureLedger.capture().

    Every container and every value in the capture is immutable, so
    serialize() may run on a separate process while the owner keeps mutating
    the ledger. A thread cannot isolate JSON work or interpreter-wide GC pauses.
    """

    owner_pid: int
    owner_loop: bool
    capacities: tuple[int, ...]
    seq: int
    next_order_id: int
    orders: tuple[tuple[tuple[OrderKey, tuple[Any, ...]], ...], ...]
    deals: tuple[tuple[tuple[str, tuple[Any, ...]], ...], ...]
    aliases: tuple[tuple[tuple[Any, Any], ...], ...]
    alias_fifo: tuple[tuple[tuple[str, str], ...], ...]
    alias_fifo_head: int
    alias_orphans: tuple[tuple[tuple[Any, Any], ...], ...]
    buckets: tuple[tuple[tuple[Any, Any], ...], ...]
    totals: tuple[tuple[tuple[Any, Any], ...], ...]
    positions: tuple[tuple[tuple[Any, Any], ...], ...]
    strategy_positions: tuple[tuple[tuple[Any, Any], ...], ...]
    incidents: tuple[tuple[tuple[Any, Any], ...], ...]
    scope_counts: tuple[tuple[tuple[Any, Any], ...], ...]
    global_fault: bool
    pending_applies: tuple[tuple[tuple[Any, Any], ...], ...]
    orphans: tuple[tuple[tuple[Any, Any], ...], ...]
    deal_slots: int

    def packets(self) -> _PacketStream:
        """Return bounded immutable inputs for process transport, including nested history.

        Send packets incrementally to a prestarted process. Keep the resulting
        checkpoint in that process for persistence; only return a small receipt.
        Passing the entire capture/result through a process executor would allow
        its IPC pickle/unpickle to hold the owner interpreter lock without a bound.
        The stream owns the rows: exhaust or close it, and the owner loop frees them in
        bounded callbacks. Do not retain the capture itself, or its release is unbounded.
        """
        return _PacketStream(tuple(getattr(self, item.name) for item in fields(self)))

    @classmethod
    def from_packets(cls, packets: Iterable[tuple[Any, ...]]) -> "LedgerCapture":
        """Assemble a complete handoff on an isolated worker, never on an event loop."""
        if _on_event_loop() or threading.current_thread() is not threading.main_thread():
            raise ExposureError("assemble checkpoint in a worker process")
        source = chain.from_iterable(packets)
        try:
            values = _restore_values(source)
            if not isinstance(values, tuple) or len(values) != len(fields(cls)):
                raise ExposureError("invalid checkpoint handoff")
            sentinel = object()
            if next(source, sentinel) is not sentinel:
                raise ExposureError("trailing checkpoint handoff")
            return cls(*values)
        except (StopIteration, RuntimeError, TypeError, ValueError) as exc:
            raise ExposureError("incomplete checkpoint handoff") from exc

    def serialize(self) -> dict[str, Any]:
        """Return detached version-2 checkpoint data with its SHA-256 checksum.

        Owner-loop captures require a separate process, including for JSON and GC.
        Synchronous offline callers on the main thread retain the dict API.
        """
        if _on_event_loop() or (
            self.owner_pid == os.getpid()
            and (self.owner_loop or threading.current_thread() is not threading.main_thread())
        ):
            raise ExposureError("serialize checkpoint in a worker process, outside the owner process")
        scalars: dict[str, Any] = {
            "capacities": list(self.capacities),
            "seq": self.seq,
            "next_order_id": self.next_order_id,
            "global_fault": self.global_fault,
            "deal_slots": self.deal_slots,
        }
        sections: dict[str, tuple[Iterable[Any], Callable[[Any], Any] | None]] = {
            "orders": (chain.from_iterable(self.orders), _order_row),
            "deals": (chain.from_iterable(self.deals), _deal_row),
            "aliases": (chain.from_iterable(self.aliases), None),
            "alias_fifo": (islice(chain.from_iterable(self.alias_fifo), self.alias_fifo_head, None), None),
            "alias_orphans": (chain.from_iterable(self.alias_orphans), None),
            "buckets": (chain.from_iterable(self.buckets), None),
            "totals": (chain.from_iterable(self.totals), None),
            "positions": (chain.from_iterable(self.positions), None),
            "strategy_positions": (chain.from_iterable(self.strategy_positions), None),
            "incidents": (chain.from_iterable(self.incidents), None),
            "scope_counts": (chain.from_iterable(self.scope_counts), None),
            "pending_applies": (chain.from_iterable(self.pending_applies), None),
            "orphans": (chain.from_iterable(self.orphans), None),
        }
        state = scalars
        for name, (source, row) in sections.items():
            state[name] = list(source) if row is None else [row(item) for item in source]
        payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
        return {"v": 2, "state": json.loads(payload), "sha256": sha256(payload.encode()).hexdigest()}


class _ChunkedFifo:
    """FIFO whose frozen() copy costs O(chunks): full chunks are immutable tuples shared with captures."""

    __slots__ = ("_sealed", "_open", "_head", "_size")

    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None:
        self._sealed: deque[tuple[tuple[str, str], ...]] = deque()
        self._open: list[tuple[str, str]] = []
        self._head = 0
        self._size = 0
        for item in items:
            self.append(item)

    def __len__(self) -> int:
        return self._size

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return islice(chain.from_iterable((*self._sealed, self._open)), self._head, None)

    def append(self, item: tuple[str, str]) -> None:
        self._open.append(item)
        self._size += 1
        if len(self._open) >= FIFO_CHUNK:
            self._sealed.append(tuple(self._open))
            self._open = []

    def popleft(self) -> tuple[str, str]:
        if self._sealed:
            chunk = self._sealed[0]
            item = chunk[self._head]
            self._head += 1
            if self._head == len(chunk):
                self._sealed.popleft()
                self._head = 0
        else:
            item = self._open[self._head]
            self._head += 1
            if self._head == len(self._open):
                self._open.clear()
                self._head = 0
        self._size -= 1
        return item

    def frozen(self) -> tuple[tuple[tuple[tuple[str, str], ...], ...], int]:
        return (*self._sealed, tuple(self._open)), self._head


class _EligibleOrders:
    """Eight fixed radix levels select the lowest eligible 64-bit order id."""

    __slots__ = ("nodes",)

    def __init__(self) -> None:
        self.nodes: dict[tuple[int, int], int] = {}

    def add(self, number: int) -> None:
        for shift in range(56, -1, -8):
            node = (shift, number >> (shift + 8))
            self.nodes[node] = self.nodes.get(node, 0) | (1 << ((number >> shift) & 255))

    def first(self) -> int | None:
        if not self.nodes:
            return None
        number = 0
        for shift in range(56, -1, -8):
            bits = self.nodes[(shift, number >> (shift + 8))]
            number |= ((bits & -bits).bit_length() - 1) << shift
        return number

    def pop(self) -> int | None:
        number = self.first()
        if number is None:
            return None
        for shift in range(0, 64, 8):
            node = (shift, number >> (shift + 8))
            remaining = self.nodes[node] & ~(1 << ((number >> shift) & 255))
            if remaining:
                self.nodes[node] = remaining
                break
            del self.nodes[node]
        return number


class PendingExposureLedger:
    __slots__ = (
        "order_capacity",
        "bucket_capacity",
        "alias_capacity",
        "deal_capacity",
        "incident_capacity",
        "reclaimed_alias_capacity",
        "orders",
        "deals",
        "aliases",
        "_buckets",
        "_totals",
        "_positions",
        "_strategy_positions",
        "_incidents",
        "_scope_counts",
        "_global_fault",
        "_recovering",
        "_replaying",
        "_pending_applies",
        "_orphans",
        "_deal_slots",
        "_order_ids",
        "_eligible",
        "_reclaimed_aliases",
        "_alias_fifo",
        "_alias_orphans",
        "_bucket_owners",
        "_total_owners",
        "_evicted_since_record",
        "_frozen_orders",
        "_frozen_deals",
        "_dirty_orders",
        "_dirty_deals",
        "next_order_id",
        "duplicate_count",
        "seq",
    )

    def __init__(
        self,
        order_capacity: int = 10000,
        bucket_capacity: int = 10000,
        alias_capacity: int = 10000,
        deal_capacity: int = 10000,
        incident_capacity: int = 10000,
        reclaimed_alias_capacity: int = 100000,
    ) -> None:
        capacities = (order_capacity, bucket_capacity, alias_capacity, deal_capacity, incident_capacity)
        if any(type(n) is not int or n < 1 for n in capacities):
            raise ValueError("capacities must be positive integers")
        if type(reclaimed_alias_capacity) is not int or reclaimed_alias_capacity < 1:
            raise ValueError("reclaimed alias capacity must be positive")
        self.order_capacity, self.bucket_capacity, self.alias_capacity, self.deal_capacity, self.incident_capacity = (
            capacities
        )
        self.reclaimed_alias_capacity = reclaimed_alias_capacity
        self.orders: dict[OrderKey, Order] = {}
        self.deals: dict[str, Deal] = {}
        self.aliases: _CheckpointMap[tuple[str, str], OrderKey] = _CheckpointMap()
        self._buckets: _CheckpointMap[OrderScope, tuple[int, int]] = _CheckpointMap()
        self._totals: _CheckpointMap[tuple[str, str, str], tuple[int, int]] = _CheckpointMap()
        self._positions: _CheckpointMap[tuple[str, str, str], int] = _CheckpointMap()
        self._strategy_positions: _CheckpointMap[tuple[str, str], int] = _CheckpointMap()
        self._incidents: _CheckpointMap[int, tuple[Scope, str]] = _CheckpointMap()
        self._scope_counts: _CheckpointMap[Scope, int] = _CheckpointMap()
        self._global_fault = False
        self._recovering = False
        self._replaying = False
        self._pending_applies: _CheckpointMap[tuple[str, str], int] = _CheckpointMap()
        self._orphans: _CheckpointMap[str, tuple[int, str | None, str | None, int]] = _CheckpointMap()
        self._deal_slots = 0
        self._order_ids: dict[int, OrderKey] = {}
        self._eligible = _EligibleOrders()
        self._reclaimed_aliases: set[tuple[str, str]] = set()
        self._alias_fifo = _ChunkedFifo()
        self._alias_orphans: _CheckpointMap[tuple[str, str], tuple[int, str | None, str | None, int | None]] = (
            _CheckpointMap()
        )
        self._bucket_owners: dict[OrderScope, int] = {}
        self._total_owners: dict[tuple[str, str, str], int] = {}
        self._evicted_since_record: list[int] = []
        self._frozen_orders: _CheckpointMap[OrderKey, tuple[Any, ...]] = _CheckpointMap()
        self._frozen_deals: _CheckpointMap[str, tuple[Any, ...]] = _CheckpointMap()
        self._dirty_orders: dict[OrderKey, None] = {}
        self._dirty_deals: dict[str, None] = {}
        self.next_order_id = 1
        self.duplicate_count = 0
        self.seq = 0

    def _flush(self) -> None:
        if self._dirty_orders:
            orders = self.orders
            frozen_orders = self._frozen_orders
            for key in self._dirty_orders:
                order = orders.get(key)
                if order is None:
                    frozen_orders.pop(key, None)
                else:
                    frozen_orders[key] = _freeze_order(order)
            self._dirty_orders.clear()
        if self._dirty_deals:
            deals = self.deals
            frozen_deals = self._frozen_deals
            for identity in self._dirty_deals:
                deal = deals.get(identity)
                if deal is None:
                    frozen_deals.pop(identity, None)
                else:
                    frozen_deals[identity] = _freeze_deal(deal)
            self._dirty_deals.clear()

    def _record(self, op: str, *args: Any) -> dict[str, Any]:
        if args and isinstance(args[0], tuple) and len(args[0]) == 5 and args[0] in self.orders:
            self._dirty_orders[args[0]] = None
        if len(args) > 1 and isinstance(args[1], str) and args[1] in self.deals:
            self._dirty_deals[args[1]] = None
        self._flush()
        self.seq += 1
        self._evicted_since_record.clear()
        return {"v": 1, "seq": self.seq, "op": op, "args": args}

    def _add_incident(self, incident: int, scope: Scope, reason: str) -> None:
        self._incidents[incident] = (scope, reason)
        self._scope_counts[scope] = self._scope_counts.get(scope, 0) + 1

    def _drop_incident(self, incident: int) -> None:
        scope, _ = self._incidents.pop(incident)
        n = self._scope_counts[scope] - 1
        if n:
            self._scope_counts[scope] = n
        else:
            del self._scope_counts[scope]

    def _fault(self, scope: Scope, message: str, capacity: bool = False) -> NoReturn:
        scope = (None, scope[1]) if scope[1] else (None, None)
        evicted = tuple(self._evicted_since_record)
        if len(self._incidents) >= self.incident_capacity:
            self._global_fault = True
            record = self._record("_replay_global_fault", message, evicted)
        else:
            incident = self.seq + 1
            self._add_incident(incident, scope, message)
            record = self._record("_replay_fault", scope, message, evicted)
        error = ExposureLimitError if capacity else ExposureError
        raise error(message, record)

    def _replay_evictions(self, evicted: list[int] | tuple[int, ...]) -> None:
        for number in evicted:
            if self._evict_one() != number:
                raise ExposureError("invalid eviction in journal")

    def _replay_global_fault(self, message: str, evicted: list[int] | tuple[int, ...]) -> dict[str, Any]:
        self._replay_evictions(evicted)
        self._global_fault = True
        return self._record("_replay_global_fault", message, tuple(evicted))

    def _replay_fault(self, scope: Scope, message: str, evicted: list[int] | tuple[int, ...]) -> dict[str, Any]:
        self._replay_evictions(evicted)
        actual_scope = (scope[0], scope[1])
        self._add_incident(self.seq + 1, actual_scope, message)
        return self._record("_replay_fault", actual_scope, message, tuple(evicted))

    def frozen(self, account: str, symbol: str) -> bool:
        return bool(
            self._global_fault
            or (self._recovering and not self._replaying)
            or self._scope_counts.get((None, None))
            or self._scope_counts.get((None, symbol))
            or self._scope_counts.get((account, None))
            or self._scope_counts.get((account, symbol))
        )

    def _number(self, value: int, scope: Scope, signed: bool = False) -> None:
        if type(value) is not int or value > MAX_QTY or value < (-MAX_QTY if signed else 0):
            self._fault(scope, "invalid or overflowing integer")

    def _key(self, key: OrderKey) -> OrderKey:
        if not isinstance(key, (tuple, list)) or len(key) != 5:
            self._fault((None, None), "invalid order identity")
        result = tuple(key)
        if (
            any(not isinstance(x, str) or not x for x in result[:4])
            or result[3] not in ("BUY", "SELL")
            or type(result[4]) is not int
            or not 0 < result[4] <= MAX_QTY
        ):
            self._fault((None, None), "invalid order identity")
        actual = self._order_ids.get(result[4])
        if actual is not None and actual != result:
            self._fault((None, None), "conflicting order identity")
        return cast(OrderKey, result)

    def _reclaimed(self, key: OrderKey) -> bool:
        if key[4] < self.next_order_id and key[4] not in self._order_ids:
            self.duplicate_count += 1
            return True
        return False

    def _eligible_order(self, key: OrderKey, order: Order) -> None:
        if (
            order.state == "terminal"
            and order.w == order.u == 0
            and order.c == order.a
            and not order.unresolved_orphans
        ):
            self._eligible.add(key[4])

    def _evict_one(self) -> int | None:
        number = self._eligible.pop()
        if number is None:
            return None
        key = self._order_ids.pop(number)
        order = self.orders.pop(key)
        self._dirty_orders[key] = None
        for deal_id in order.deals:
            del self.deals[deal_id]
            self._dirty_deals[deal_id] = None
            self._deal_slots -= 1
        for alias in order.aliases:
            del self.aliases[alias]
            self._reclaimed_aliases.add(alias)
            self._alias_fifo.append(alias)
            if len(self._alias_fifo) > self.reclaimed_alias_capacity:
                self._reclaimed_aliases.remove(self._alias_fifo.popleft())
        bucket = key[:4]
        total = (key[1], key[2], key[3])
        self._bucket_owners[bucket] -= 1
        self._total_owners[total] -= 1
        if not self._bucket_owners[bucket]:
            del self._bucket_owners[bucket]
            del self._buckets[bucket]
        if not self._total_owners[total]:
            del self._total_owners[total]
            del self._totals[total]
        self._evicted_since_record.append(number)
        return number

    def _reclaim_or_fault(self, scope: Scope, message: str, budget: int) -> int:
        number = self._eligible.first()
        if number is None:
            self._fault(scope, message, True)
        order = self.orders[self._order_ids[number]]
        cost = 1 + len(order.deals) + len(order.aliases)
        if cost > budget:
            self._fault(scope, "reclaim budget exhausted", True)
        self._evict_one()
        return budget - cost

    def _order(self, key: OrderKey) -> Order:
        order = self.orders.get(key)
        if order is None:
            self._fault((key[0], key[2]), "unknown order")
        return order

    def set_strategy_position(self, strategy: str, symbol: str, qty: int) -> dict[str, Any]:
        self._number(qty, (None, symbol), True)
        key = (strategy, symbol)
        if not strategy or not symbol or key in self._strategy_positions:
            self._fault((None, symbol or None), "invalid or duplicate strategy position")
        if len(self._strategy_positions) >= self.bucket_capacity:
            self._fault((None, symbol), "position capacity", True)
        self._strategy_positions[key] = qty
        return self._record("set_strategy_position", strategy, symbol, qty)

    def set_position(self, account: str, strategy: str, symbol: str, qty: int) -> dict[str, Any]:
        self._number(qty, (account, symbol), True)
        key = (account, strategy, symbol)
        if not account or not strategy or not symbol or key in self._positions:
            self._fault((account or None, symbol or None), "invalid or duplicate account position")
        if (strategy, symbol) not in self._strategy_positions:
            self._fault((account, symbol), "missing strategy position")
        if len(self._positions) >= self.bucket_capacity:
            self._fault((account, symbol), "position capacity", True)
        self._positions[key] = qty
        return self._record("set_position", account, strategy, symbol, qty)

    def observe_position(self, account: str, strategy: str, symbol: str, qty: int) -> dict[str, Any] | None:
        """Adopt an externally settled position for a single-account book.

        Additive API for SharedAdmission: the platform PositionStore is the
        position truth and fills are applied there, so admission copies the
        settled net into both the account and the strategy position before each
        decision. Valid only while one trading account is configured, because the
        strategy total is set equal to the account position. Returns None when the
        position is unchanged, else the journal record.
        """
        scope = (account or None, symbol or None)
        self._number(qty, scope, True)
        if not account or not strategy or not symbol:
            self._fault(scope, "invalid observed position")
        key = (account, strategy, symbol)
        strategy_key = (strategy, symbol)
        if self._positions.get(key) == qty and self._strategy_positions.get(strategy_key) == qty:
            return None
        if self._pending_applies.get(strategy_key):
            self._fault((account, symbol), "observed position during unfinished apply")
        new_keys = (key not in self._positions) + (strategy_key not in self._strategy_positions)
        if new_keys and max(len(self._positions), len(self._strategy_positions)) + 1 > self.bucket_capacity:
            self._fault((account, symbol), "position capacity", True)
        self._strategy_positions[strategy_key] = qty
        self._positions[key] = qty
        return self._record("observe_position", account, strategy, symbol, qty)

    def settle_external(self, key: OrderKey, cumulative: int) -> dict[str, Any] | None:
        """Retire filled quantity that the external PositionStore has already applied.

        Additive API for SharedAdmission: moves the fill delta out of working
        exposure without booking it as unapplied, because observe_position
        carries the settled position. Call only after the PositionStore applied
        the fill; calling earlier under-counts exposure until the next observation.
        """
        key = self._key(key)
        if self._reclaimed(key):
            return None
        order = self._order(key)
        self._number(cumulative, (key[0], key[2]))
        if order.u or order.d:
            self._fault((key[0], key[2]), "external settlement mixed with ledger deals")
        if cumulative == order.c:
            return None
        if cumulative < order.c or cumulative > order.q or cumulative - order.c > order.w:
            self._fault((key[0], key[2]), "contradictory cumulative fill")
        delta = cumulative - order.c
        self._change(key, -delta, 0)
        order.c = cumulative
        order.a += delta
        order.w -= delta
        self._eligible_order(key, order)
        return self._record("settle_external", key, cumulative)

    def position(self, account: str, strategy: str, symbol: str) -> int:
        return self._positions[(account, strategy, symbol)]

    def strategy_position(self, strategy: str, symbol: str) -> int:
        return self._strategy_positions[(strategy, symbol)]

    def sums(self, account: str, strategy: str, symbol: str, side: str) -> tuple[int, int]:
        values = self._buckets.get((account, strategy, symbol, side))
        return (values[0], values[1]) if values else (0, 0)

    def account_working(self, account: str, symbol: str, side: str) -> int:
        """Working lots on one side of a symbol, summed over every strategy of the account."""
        return sum(
            values[0]
            for (owner, _strategy, held, held_side), values in self._buckets.items()
            if owner == account and held == symbol and held_side == side
        )

    def total_sums(self, strategy: str, symbol: str, side: str) -> tuple[int, int]:
        values = self._totals.get((strategy, symbol, side))
        return (values[0], values[1]) if values else (0, 0)

    def _change(self, key: OrderKey, dw: int, du: int) -> None:
        bucket_key = key[:4]
        total_key = (key[1], key[2], key[3])
        bucket = self._buckets[bucket_key]
        total = self._totals[total_key]
        for values in (bucket, total):
            if not (0 <= values[0] + dw <= MAX_QTY and 0 <= values[1] + du <= MAX_QTY):
                self._fault((key[0], key[2]), "aggregate overflow or underflow")
        self._buckets[bucket_key] = (bucket[0] + dw, bucket[1] + du)
        self._totals[total_key] = (total[0] + dw, total[1] + du)

    def _admissible(
        self, key: OrderKey, qty: int, account_limit: int, strategy_limit: int, reduce_only: bool, own: int = 0
    ) -> None:
        account, strategy, symbol, side, _ = key
        scope = (account, symbol)
        self._number(qty, scope)
        self._number(account_limit, scope)
        self._number(strategy_limit, scope)
        if not qty:
            raise ExposureLimitError("quantity must be positive")
        if self.frozen(account, symbol):
            raise ExposureLimitError("scope frozen")
        p = self._positions.get((account, strategy, symbol))
        total_p = self._strategy_positions.get((strategy, symbol))
        if p is None or total_p is None:
            raise ExposureLimitError("position not initialized")
        for position, buy, sell, limit in (
            (
                p,
                self.sums(account, strategy, symbol, "BUY"),
                self.sums(account, strategy, symbol, "SELL"),
                account_limit,
            ),
            (
                total_p,
                self.total_sums(strategy, symbol, "BUY"),
                self.total_sums(strategy, symbol, "SELL"),
                strategy_limit,
            ),
        ):
            effective = position + buy[1] - sell[1]
            working = (buy[0] if side == "BUY" else sell[0]) - own
            if abs(effective) > MAX_QTY or working < 0 or working + qty > MAX_QTY:
                self._fault(scope, "admission arithmetic overflow")
            reducing = (effective > 0 and side == "SELL" and working + qty <= effective) or (
                effective < 0 and side == "BUY" and working + qty <= -effective
            )
            if self._pending_applies.get((strategy, symbol)):
                reducing = False
            exposure = effective + (working + qty if side == "BUY" else -working - qty)
            if abs(exposure) > MAX_QTY:
                self._fault(scope, "admission arithmetic overflow")
            if (reduce_only and not reducing) or (abs(exposure) > limit and not reducing):
                raise ExposureLimitError("position limit")

    def admit(
        self, scope: OrderScope, qty: int, account_limit: int, strategy_limit: int, reduce_only: bool = False
    ) -> dict[str, Any]:
        if (
            not isinstance(scope, (tuple, list))
            or len(scope) != 4
            or any(not isinstance(item, str) or not item for item in scope)
            or scope[3] not in ("BUY", "SELL")
        ):
            self._fault((None, None), "invalid order scope")
        if self.next_order_id > MAX_QTY:
            self._fault((None, None), "order id exhausted", True)
        key: OrderKey = (scope[0], scope[1], scope[2], scope[3], self.next_order_id)
        self._admissible(key, qty, account_limit, strategy_limit, reduce_only)
        bk = key[:4]
        tk = (key[1], key[2], key[3])
        budget = MAX_QTY if self._replaying else RECLAIM_BUDGET
        while (
            len(self.orders) >= self.order_capacity
            or (bk not in self._buckets and len(self._buckets) >= self.bucket_capacity)
            or (tk not in self._totals and len(self._totals) >= self.bucket_capacity)
        ):
            budget = self._reclaim_or_fault((key[0], key[2]), "order or bucket capacity", budget)
        if bk not in self._buckets:
            self._buckets[bk] = (0, 0)
        if tk not in self._totals:
            self._totals[tk] = (0, 0)
        self._change(key, qty, 0)
        self.orders[key] = Order(q=qty, w=qty)
        self._dirty_orders[key] = None
        self._order_ids[key[4]] = key
        self._bucket_owners[bk] = self._bucket_owners.get(bk, 0) + 1
        self._total_owners[tk] = self._total_owners.get(tk, 0) + 1
        self.next_order_id += 1
        record = self._record("admit", tuple(scope), qty, account_limit, strategy_limit, reduce_only)
        record["order_id"] = key[4]
        return record

    def revalidate(self, key: OrderKey, account_limit: int, strategy_limit: int, reduce_only: bool = False) -> None:
        key = self._key(key)
        order = self._order(key)
        if order.state != "reserved" or order.w != order.q or order.c or order.amend_target:
            raise ExposureLimitError("order has no complete unsent reservation")
        self._admissible(key, order.w, account_limit, strategy_limit, reduce_only, order.w)

    def revalidate_marked(self, key: OrderKey, account_limit: int, strategy_limit: int, reduce_only: bool) -> None:
        """Recheck the send owner after its durability wait, without issuing a second permit."""
        key = self._key(key)
        order = self._order(key)
        if order.state != "send_uncertain" or order.w != order.q or order.c or order.amend_target:
            raise ExposureLimitError("send reservation changed")
        self._admissible(key, order.w, account_limit, strategy_limit, reduce_only, order.w)

    def amend_reserve(
        self, key: OrderKey, new_qty: int, account_limit: int, strategy_limit: int, reduce_only: bool = False
    ) -> dict[str, Any]:
        key = self._key(key)
        order = self._order(key)
        self._number(new_qty, (key[0], key[2]))
        if (
            order.state not in ("reserved", "working", "send_uncertain")
            or order.amend_target
            or new_qty < order.c
            or not new_qty
        ):
            self._fault((key[0], key[2]), "invalid amend")
        increment = max(0, new_qty - order.q)
        if increment:
            self._admissible(key, increment, account_limit, strategy_limit, reduce_only)
            self._change(key, increment, 0)
            order.w += increment
        order.amend_old = order.q
        order.amend_target = new_qty
        order.amend_id = self.seq + 1
        order.q = max(order.q, new_qty)
        return self._record("amend_reserve", key, new_qty, account_limit, strategy_limit, reduce_only)

    def amend_confirm(self, key: OrderKey, new_qty: int, amend_id: int) -> dict[str, Any]:
        key = self._key(key)
        order = self._order(key)
        self._number(new_qty, (key[0], key[2]))
        if not order.amend_target or order.amend_target != new_qty or new_qty < order.c or order.amend_id != amend_id:
            self._fault((key[0], key[2]), "invalid amend confirmation")
        release = order.q - new_qty
        if release > order.w:
            self._fault((key[0], key[2]), "amend exceeds working")
        self._change(key, -release, 0)
        order.w -= release
        order.q = new_qty
        order.amend_target = order.amend_old = order.amend_id = 0
        return self._record("amend_confirm", key, new_qty, amend_id)

    def amend_reject(self, key: OrderKey, amend_id: int) -> dict[str, Any]:
        key = self._key(key)
        order = self._order(key)
        if not order.amend_target or order.c > order.amend_old or order.amend_id != amend_id:
            self._fault((key[0], key[2]), "invalid amend rejection")
        release = order.q - order.amend_old
        if release > order.w:
            self._fault((key[0], key[2]), "amend exceeds working")
        self._change(key, -release, 0)
        order.w -= release
        order.q = order.amend_old
        order.amend_old = order.amend_target = order.amend_id = 0
        return self._record("amend_reject", key, amend_id)

    def _cumulative(self, key: OrderKey, order: Order, cumulative: int) -> None:
        self._number(cumulative, (key[0], key[2]))
        if cumulative < order.c or cumulative > order.q or cumulative - order.c > order.w:
            self._fault((key[0], key[2]), "contradictory cumulative fill")
        delta = cumulative - order.c
        self._change(key, -delta, delta)
        order.c = cumulative
        order.w -= delta
        order.u += delta

    def _alias_identity(self, trade_date: str | None, alias: str) -> tuple[str, str]:
        if not isinstance(trade_date, str) or not trade_date or not isinstance(alias, str) or not alias:
            self._fault((None, None), "invalid dated broker alias")
        return (trade_date, alias)

    def ack(
        self, key: OrderKey, alias: str | None = None, cumulative: int | None = None, trade_date: str | None = None
    ) -> dict[str, Any] | None:
        key = self._key(key)
        if self._reclaimed(key):
            return None
        order = self._order(key)
        if order.state in ("terminal", "terminal_unresolved"):
            self._fault((key[0], key[2]), "ack after terminal")
        if alias is not None:
            identity = self._alias_identity(trade_date, alias)
            if identity in self._reclaimed_aliases or (identity in self.aliases and self.aliases[identity] != key):
                self._fault((None, None), "conflicting broker alias")
            orphan = self._alias_orphans.get(identity)
            if orphan is not None and ((orphan[1] and orphan[1] != key[0]) or (orphan[2] and orphan[2] != key[2])):
                self._fault((None, None), "alias orphan attribution mismatch")
            budget = MAX_QTY if self._replaying else RECLAIM_BUDGET
            while identity not in self.aliases and len(self.aliases) >= self.alias_capacity:
                budget = self._reclaim_or_fault((key[0], key[2]), "alias capacity", budget)
        previous_c = order.c
        if cumulative is not None:
            self._cumulative(key, order, cumulative)
        if order.state == "working" and (alias is None or identity in self.aliases) and order.c == previous_c:
            return None
        if alias is not None:
            if identity not in self.aliases:
                self.aliases[identity] = key
                order.aliases.append(identity)
                if identity in self._alias_orphans:
                    order.unresolved_orphans += 1
        order.state = "working"
        return self._record("ack", key, alias, cumulative, trade_date)

    def terminal(self, key: OrderKey, cumulative: int | None = None) -> dict[str, Any] | None:
        key = self._key(key)
        if self._reclaimed(key):
            return None
        order = self._order(key)
        if cumulative is not None:
            self._number(cumulative, (key[0], key[2]))
        if order.state == "terminal":
            if cumulative is None or cumulative == order.c:
                return None
            self._fault((key[0], key[2]), "contradictory terminal")
        if cumulative is None:
            if order.state == "terminal_unresolved":
                return None
            order.state = "terminal_unresolved"
        else:
            self._cumulative(key, order, cumulative)
            self._change(key, -order.w, 0)
            order.w = 0
            order.state = "terminal"
            order.amend_old = order.amend_target = order.amend_id = 0
            self._eligible_order(key, order)
        return self._record("terminal", key, cumulative)

    def reject_unsent(self, key: OrderKey) -> dict[str, Any] | None:
        key = self._key(key)
        order = self._order(key)
        if order.state == "terminal" and order.c == 0:
            return None
        if order.state != "reserved" or order.c or order.d:
            self._fault((key[0], key[2]), "unsent rejection not proven")
        self._change(key, -order.w, 0)
        order.w = 0
        order.state = "terminal"
        self._eligible_order(key, order)
        return self._record("reject_unsent", key)

    def abort_uncalled(self, key: OrderKey) -> dict[str, Any] | None:
        """Close a send_uncertain order whose broker call the consumer proves it never made.

        The command consumer takes a published NEW after mark_sent was journalled, re-checks HALT and the
        command deadline, and aborts without touching the SDK. That is the only proof this accepts; it is
        allowed only from send_uncertain and only while the order has no ack, alias, deal, fill or pending
        amend. Any other state is contradictory evidence: the scope freezes and the reservation stays.
        A repeat on an order already closed without any evidence of a send is a no-op, so the
        reservation is released exactly once.
        """
        key = self._key(key)
        if self._reclaimed(key):
            return None
        order = self._order(key)
        clean = not (order.c or order.d or order.u or order.a or order.aliases or order.deals or order.amend_target)
        if order.state == "terminal" and clean:
            return None
        if order.state != "send_uncertain" or not clean:
            self._fault((key[0], key[2]), "abort of an order not provably uncalled")
        self._change(key, -order.w, 0)
        order.w = 0
        order.state = "terminal"
        self._eligible_order(key, order)
        return self._record("abort_uncalled", key)

    def mark_sent(self, key: OrderKey) -> dict[str, Any] | None:
        key = self._key(key)
        order = self._order(key)
        if order.state == "send_uncertain":
            return None
        if order.state != "reserved":
            self._fault((key[0], key[2]), "invalid send transition")
        order.state = "send_uncertain"
        return self._record("mark_sent", key)

    def observe_deal(self, key: OrderKey, deal_id: str, qty: int) -> dict[str, Any] | None:
        key = self._key(key)
        if self._reclaimed(key):
            return None
        order = self._order(key)
        self._number(qty, (key[0], key[2]))
        if not isinstance(deal_id, str) or not deal_id or not qty:
            self._fault((key[0], key[2]), "invalid deal identity or quantity")
        deal = self.deals.get(deal_id)
        if deal is not None:
            if deal.key != key or deal.qty != qty:
                self._fault((None, None), "conflicting deal identity")
            return None
        orphan = self._orphans.get(deal_id)
        if orphan is not None and (
            orphan[3] != qty or (orphan[1] and orphan[1] != key[0]) or (orphan[2] and orphan[2] != key[2])
        ):
            self._fault((None, None), "orphan attribution mismatch")
        new_d = order.d + qty
        if new_d > order.q or (order.state == "terminal" and new_d > order.c):
            self._fault((key[0], key[2]), "deal exceeds order or terminal cumulative")
        budget = MAX_QTY if self._replaying else RECLAIM_BUDGET
        while deal_id not in self._orphans and self._deal_slots >= self.deal_capacity:
            budget = self._reclaim_or_fault((key[0], key[2]), "deal capacity", budget)
        new_c = max(order.c, new_d)
        self._cumulative(key, order, new_c)
        order.d = new_d
        self.deals[deal_id] = Deal(key, qty)
        self._dirty_deals[deal_id] = None
        order.deals.append(deal_id)
        if deal_id not in self._orphans:
            self._deal_slots += 1
        else:
            order.unresolved_orphans += 1
        return self._record("observe_deal", key, deal_id, qty)

    def begin_apply(self, key: OrderKey, deal_id: str) -> dict[str, Any] | None:
        key = self._key(key)
        if self._reclaimed(key):
            return None
        deal = self.deals.get(deal_id)
        if deal is None or deal.key != key:
            self._fault((key[0], key[2]), "unknown deal")
        if deal.state == "applied":
            return None
        if deal.state != "observed":
            raise ExposureError("deal application already unresolved")
        if len(self._incidents) >= self.incident_capacity:
            self._fault((key[0], key[2]), "incident capacity", True)
        incident = self.seq + 1
        self._add_incident(incident, (key[0], key[2]), "apply")
        strategy_scope = (key[1], key[2])
        self._pending_applies[strategy_scope] = self._pending_applies.get(strategy_scope, 0) + 1
        deal.incident = incident
        deal.state = "begun"
        self._dirty_deals[deal_id] = None
        return self._record("begin_apply", key, deal_id)

    def _active_deal(self, key: OrderKey, deal_id: str, incident_id: int) -> Deal:
        deal = self.deals.get(deal_id)
        if deal is None or deal.key != key or deal.incident != incident_id or deal.state not in ("begun", "unknown"):
            raise ExposureError("stale or unknown application incident")
        return deal

    def _end_apply(self, key: OrderKey, incident: int) -> None:
        self._drop_incident(incident)
        strategy_scope = (key[1], key[2])
        count = self._pending_applies[strategy_scope] - 1
        if count:
            self._pending_applies[strategy_scope] = count
        else:
            del self._pending_applies[strategy_scope]

    def _applied(self, key: OrderKey, deal: Deal) -> None:
        order = self._order(key)
        if deal.qty > order.u:
            self._fault((key[0], key[2]), "applied deal exceeds unbooked")
        pk = key[:3]
        sk = (key[1], key[2])
        sign = 1 if key[3] == "BUY" else -1
        p = self._positions[pk] + sign * deal.qty
        tp = self._strategy_positions[sk] + sign * deal.qty
        self._number(p, (key[0], key[2]), True)
        self._number(tp, (key[0], key[2]), True)
        self._change(key, 0, -deal.qty)
        order.u -= deal.qty
        order.a += deal.qty
        self._positions[pk] = p
        self._strategy_positions[sk] = tp
        deal.state = "applied"
        self._end_apply(key, deal.incident)
        self._eligible_order(key, order)

    def finish_apply(self, key: OrderKey, deal_id: str, incident_id: int) -> dict[str, Any]:
        key = self._key(key)
        deal = self._active_deal(key, deal_id, incident_id)
        if deal.state != "begun":
            raise ExposureError("unknown outcome needs explicit resolution")
        self._applied(key, deal)
        return self._record("finish_apply", key, deal_id, incident_id)

    def fail_apply(self, key: OrderKey, deal_id: str, incident_id: int) -> dict[str, Any]:
        key = self._key(key)
        deal = self._active_deal(key, deal_id, incident_id)
        if deal.state != "begun":
            raise ExposureError("unknown outcome needs explicit resolution")
        self._end_apply(key, incident_id)
        deal.state = "observed"
        deal.incident = 0
        return self._record("fail_apply", key, deal_id, incident_id)

    def mark_unknown(self, key: OrderKey, deal_id: str, incident_id: int) -> dict[str, Any] | None:
        key = self._key(key)
        deal = self._active_deal(key, deal_id, incident_id)
        if deal.state == "unknown":
            return None
        deal.state = "unknown"
        return self._record("mark_unknown", key, deal_id, incident_id)

    def resolve(self, key: OrderKey, deal_id: str, incident_id: int, applied: bool) -> dict[str, Any]:
        key = self._key(key)
        deal = self._active_deal(key, deal_id, incident_id)
        if deal.state != "unknown" or type(applied) is not bool:
            raise ExposureError("resolution requires an unknown outcome and explicit result")
        if applied:
            self._applied(key, deal)
        else:
            self._end_apply(key, incident_id)
            deal.state = "observed"
            deal.incident = 0
        return self._record("resolve", key, deal_id, incident_id, applied)

    def orphan(self, account: str | None, symbol: str | None, deal_id: str, qty: int) -> dict[str, Any] | None:
        self._number(qty, (None, None))
        if not isinstance(deal_id, str) or not deal_id or not qty:
            self._fault((None, None), "invalid orphan")
        previous = self._orphans.get(deal_id)
        if previous is not None:
            if previous[1:] != (account, symbol, qty):
                self._fault((None, None), "conflicting orphan identity")
            return None
        known = self.deals.get(deal_id)
        if known is not None:
            if known.qty != qty or (account and account != known.key[0]) or (symbol and symbol != known.key[2]):
                self._fault((None, None), "conflicting orphan identity")
            return None
        budget = MAX_QTY if self._replaying else RECLAIM_BUDGET
        while self._deal_slots >= self.deal_capacity:
            budget = self._reclaim_or_fault((None, None), "deal capacity", budget)
        if len(self._incidents) >= self.incident_capacity:
            self._fault((None, None), "incident capacity", True)
        scope = (None, symbol or None) if account else (None, None)
        incident = self.seq + 1
        self._add_incident(incident, scope, "orphan")
        self._orphans[deal_id] = (incident, account, symbol, qty)
        self._deal_slots += 1
        return self._record("orphan", account, symbol, deal_id, qty)

    def resolve_orphan(self, incident_id: int, deal_id: str) -> dict[str, Any]:
        incident = self._incidents.get(incident_id)
        orphan = self._orphans.get(deal_id)
        deal = self.deals.get(deal_id)
        if incident is None or incident[1] != "orphan" or orphan is None or orphan[0] != incident_id or deal is None:
            raise ExposureError("stale or unknown orphan incident")
        if (
            deal.qty != orphan[3]
            or (orphan[1] and deal.key[0] != orphan[1])
            or (orphan[2] and deal.key[2] != orphan[2])
        ):
            self._fault((None, None), "orphan attribution mismatch")
        self._drop_incident(incident_id)
        del self._orphans[deal_id]
        order = self._order(deal.key)
        self._dirty_orders[deal.key] = None
        order.unresolved_orphans -= 1
        self._eligible_order(deal.key, order)
        return self._record("resolve_orphan", incident_id, deal_id)

    def _reclaimed_key(self, key: OrderKey) -> OrderKey | None:
        if (
            not isinstance(key, (tuple, list))
            or len(key) != 5
            or any(not isinstance(item, str) or not item for item in key[:4])
            or key[3] not in ("BUY", "SELL")
            or type(key[4]) is not int
            or not 0 < key[4] < self.next_order_id
            or key[4] in self._order_ids
        ):
            return None
        return cast(OrderKey, tuple(key))

    def resolve_reclaimed_orphan(self, incident_id: int, deal_id: str, key: OrderKey, qty: int) -> dict[str, Any]:
        """Clear one orphan incident for a late duplicate deal of a reclaimed order.

        The caller supplies the original order identity, deal id and quantity. Only that orphan
        incident and its deal slot are released; positions, exposure, issued order ids and
        reclaimed aliases never change, so the deal cannot be booked twice. A deal already
        attributed to a live order needs resolve_orphan. Any inexact attribution raises
        without a journal record and keeps every freeze.
        """
        reclaimed = self._reclaimed_key(key)
        if (
            reclaimed is None
            or type(incident_id) is not int
            or not isinstance(deal_id, str)
            or type(qty) is not int
            or deal_id in self.deals
        ):
            raise ExposureError("stale or inexact reclaimed orphan")
        incident = self._incidents.get(incident_id)
        orphan = self._orphans.get(deal_id)
        if (
            incident is None
            or incident[1] != "orphan"
            or orphan is None
            or orphan[0] != incident_id
            or orphan[3] != qty
            or (orphan[1] and orphan[1] != reclaimed[0])
            or (orphan[2] and orphan[2] != reclaimed[2])
        ):
            raise ExposureError("stale or inexact reclaimed orphan")
        self._drop_incident(incident_id)
        del self._orphans[deal_id]
        self._deal_slots -= 1
        return self._record("resolve_reclaimed_orphan", incident_id, deal_id, reclaimed, qty)

    def _alias_lookup(
        self, trade_date: str, alias: str, account: str | None, symbol: str | None
    ) -> tuple[OrderKey | None, bool]:
        identity = self._alias_identity(trade_date, alias)
        key = self.aliases.get(identity)
        if key is not None:
            if (account and account != key[0]) or (symbol and symbol != key[2]):
                self._fault((None, None), "alias attribution mismatch")
            return key, False
        if identity in self._reclaimed_aliases:
            self.duplicate_count += 1
            return None, True
        return None, False

    def alias_report(
        self, trade_date: str, alias: str, account: str | None, symbol: str | None, cumulative: int | None = None
    ) -> dict[str, Any] | None:
        key, duplicate = self._alias_lookup(trade_date, alias, account, symbol)
        if duplicate:
            return None
        if key is not None:
            if self.orders[key].state == "terminal":
                return self.terminal(key, cumulative)
            return self.ack(key, cumulative=cumulative)
        if cumulative is not None:
            self._number(cumulative, (account, symbol))
        identity = (trade_date, alias)
        previous = self._alias_orphans.get(identity)
        if previous is not None:
            if previous[1:] != (account, symbol, cumulative):
                self._fault((None, None), "conflicting alias orphan")
            return None
        if len(self._incidents) >= self.incident_capacity:
            self._fault((account, symbol), "incident capacity", True)
        incident = self.seq + 1
        scope = (None, symbol or None) if account else (None, None)
        self._add_incident(incident, scope, "alias orphan")
        self._alias_orphans[identity] = (incident, account, symbol, cumulative)
        return self._record("alias_report", trade_date, alias, account, symbol, cumulative)

    def observe_alias_deal(
        self, trade_date: str, alias: str, account: str | None, symbol: str | None, deal_id: str, qty: int
    ) -> dict[str, Any] | None:
        key, duplicate = self._alias_lookup(trade_date, alias, account, symbol)
        if duplicate:
            return None
        if key is not None:
            return self.observe_deal(key, deal_id, qty)
        self._number(qty, (None, None))
        if not isinstance(deal_id, str) or not deal_id or not qty:
            self._fault((None, None), "invalid alias deal")
        if deal_id in self.deals:
            return self.alias_report(trade_date, alias, account, symbol)
        return self.orphan(account, symbol, deal_id, qty)

    def resolve_alias_report(self, incident_id: int, trade_date: str, alias: str) -> dict[str, Any]:
        identity = self._alias_identity(trade_date, alias)
        orphan = self._alias_orphans.get(identity)
        if orphan is None or orphan[0] != incident_id:
            raise ExposureError("stale or unknown alias orphan")
        self._drop_incident(incident_id)
        del self._alias_orphans[identity]
        key = self.aliases.get(identity)
        if key is not None:
            order = self.orders[key]
            self._dirty_orders[key] = None
            order.unresolved_orphans -= 1
            self._eligible_order(key, order)
        return self._record("resolve_alias_report", incident_id, trade_date, alias)

    def complete_recovery(self) -> dict[str, Any]:
        if self._incidents or self._global_fault:
            raise ExposureError("unresolved recovery incidents")
        if not self._recovering and not self._replaying:
            raise ExposureError("recovery is not active")
        self._recovering = False
        return self._record("complete_recovery")

    def resolve_fault(self, incident_id: int) -> dict[str, Any]:
        incident = self._incidents.get(incident_id)
        if incident is None or incident[1] in ("apply", "orphan", "alias orphan", "unknown order"):
            raise ExposureError("stale or unknown fault incident")
        self._drop_incident(incident_id)
        return self._record("resolve_fault", incident_id)

    def capture(self) -> LedgerCapture:
        """Return an immutable copy at this journal boundary using prepared chunks.

        Owner-loop cost copies chunk references, never ledger rows or JSON.
        Call serialize() on the result from a worker process; it shares nothing mutable with the ledger.
        """
        self._flush()
        fifo, fifo_head = self._alias_fifo.frozen()
        return LedgerCapture(
            owner_pid=os.getpid(),
            owner_loop=_on_event_loop(),
            capacities=(
                self.order_capacity,
                self.bucket_capacity,
                self.alias_capacity,
                self.deal_capacity,
                self.incident_capacity,
                self.reclaimed_alias_capacity,
            ),
            seq=self.seq,
            next_order_id=self.next_order_id,
            orders=self._frozen_orders.frozen(),
            deals=self._frozen_deals.frozen(),
            aliases=self.aliases.frozen(),
            alias_fifo=fifo,
            alias_fifo_head=fifo_head,
            alias_orphans=self._alias_orphans.frozen(),
            buckets=self._buckets.frozen(),
            totals=self._totals.frozen(),
            positions=self._positions.frozen(),
            strategy_positions=self._strategy_positions.frozen(),
            incidents=self._incidents.frozen(),
            scope_counts=self._scope_counts.frozen(),
            global_fault=self._global_fault,
            pending_applies=self._pending_applies.frozen(),
            orphans=self._orphans.frozen(),
            deal_slots=self._deal_slots,
        )

    def snapshot(self) -> LedgerCapture | dict[str, Any]:
        """Return detached checkpoint data for atomic storage at this journal boundary.

        On an event loop return an immutable LedgerCapture; call its serialize() on
        a worker process. Outside an event loop retain the detached version-2 dict API.
        capture() always returns a LedgerCapture, regardless of calling context.
        """
        captured = self.capture()
        return captured if _on_event_loop() else captured.serialize()

    @classmethod
    def _from_snapshot(cls, snapshot: dict[str, Any], capacities: dict[str, int]) -> "PendingExposureLedger":
        try:
            if set(snapshot) != {"v", "state", "sha256"} or snapshot["v"] != 2:
                raise ValueError("invalid snapshot version")
            state = snapshot["state"]
            payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
            if sha256(payload.encode()).hexdigest() != snapshot["sha256"]:
                raise ValueError("snapshot checksum mismatch")
            state = json.loads(payload)
            names = (
                "order_capacity",
                "bucket_capacity",
                "alias_capacity",
                "deal_capacity",
                "incident_capacity",
                "reclaimed_alias_capacity",
            )
            if len(state["capacities"]) != len(names):
                raise ValueError("invalid snapshot capacities")
            saved_capacities = dict(zip(names, state["capacities"], strict=True))
            if any(saved_capacities.get(name) != value for name, value in capacities.items()):
                raise ValueError("snapshot capacities differ")
            ledger = cls(**saved_capacities)
            ledger.seq = state["seq"]
            ledger.next_order_id = state["next_order_id"]
            ledger.orders = {tuple(key): Order(**value) for key, value in state["orders"]}
            for key, order in ledger.orders.items():
                order.aliases = [(alias[0], alias[1]) for alias in order.aliases]
                ledger._order_ids[key[4]] = key
                bucket = key[:4]
                total = (key[1], key[2], key[3])
                ledger._bucket_owners[bucket] = ledger._bucket_owners.get(bucket, 0) + 1
                ledger._total_owners[total] = ledger._total_owners.get(total, 0) + 1
                ledger._eligible_order(key, order)
            ledger.deals = {
                identity: Deal(tuple(value["key"]), value["qty"], value["state"], value["incident"])
                for identity, value in state["deals"]
            }
            ledger.aliases = _CheckpointMap(
                ({tuple(identity): tuple(key) for identity, key in state["aliases"]}).items()
            )
            ledger._alias_fifo = _ChunkedFifo(tuple(identity) for identity in state["alias_fifo"])
            ledger._reclaimed_aliases = set(ledger._alias_fifo)
            ledger._alias_orphans = _CheckpointMap(
                ({tuple(identity): tuple(value) for identity, value in state["alias_orphans"]}).items()
            )
            ledger._buckets = _CheckpointMap(({tuple(key): tuple(value) for key, value in state["buckets"]}).items())
            ledger._totals = _CheckpointMap(({tuple(key): tuple(value) for key, value in state["totals"]}).items())
            ledger._positions = _CheckpointMap(({tuple(key): value for key, value in state["positions"]}).items())
            ledger._strategy_positions = _CheckpointMap(
                ({tuple(key): value for key, value in state["strategy_positions"]}).items()
            )
            ledger._incidents = _CheckpointMap(
                ({incident: (tuple(value[0]), value[1]) for incident, value in state["incidents"]}).items()
            )
            ledger._scope_counts = _CheckpointMap(({tuple(key): value for key, value in state["scope_counts"]}).items())
            ledger._global_fault = state["global_fault"]
            ledger._pending_applies = _CheckpointMap(
                ({tuple(key): value for key, value in state["pending_applies"]}).items()
            )
            ledger._orphans = _CheckpointMap(({identity: tuple(value) for identity, value in state["orphans"]}).items())
            ledger._deal_slots = state["deal_slots"]
            ledger._frozen_orders = _CheckpointMap(
                ({key: _freeze_order(order) for key, order in ledger.orders.items()}).items()
            )
            ledger._frozen_deals = _CheckpointMap(
                ({identity: _freeze_deal(deal) for identity, deal in ledger.deals.items()}).items()
            )
            if (
                type(ledger.seq) is not int
                or ledger.seq < 0
                or type(ledger.next_order_id) is not int
                or not 1 <= ledger.next_order_id <= MAX_QTY + 1
                or any(not 0 < order_id < ledger.next_order_id for order_id in ledger._order_ids)
            ):
                raise ValueError("invalid snapshot sequence")
            return ledger
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise ExposureError("invalid checkpoint") from exc

    @classmethod
    def replay(
        cls,
        records: list[dict[str, Any] | None],
        *,
        snapshot: dict[str, Any] | None = None,
        **capacities: int,
    ) -> "PendingExposureLedger":
        ledger = cls(**capacities) if snapshot is None else cls._from_snapshot(snapshot, capacities)
        ledger._replaying = True
        allowed = {
            "set_strategy_position",
            "set_position",
            "observe_position",
            "settle_external",
            "admit",
            "amend_reserve",
            "amend_confirm",
            "amend_reject",
            "ack",
            "terminal",
            "reject_unsent",
            "abort_uncalled",
            "mark_sent",
            "observe_deal",
            "begin_apply",
            "finish_apply",
            "fail_apply",
            "mark_unknown",
            "resolve",
            "orphan",
            "resolve_orphan",
            "resolve_reclaimed_orphan",
            "alias_report",
            "resolve_alias_report",
            "resolve_fault",
            "complete_recovery",
            "_replay_fault",
            "_replay_global_fault",
        }
        for index, record in enumerate(records):
            if not isinstance(record, dict) or not {"v", "seq", "op", "args"} <= record.keys():
                if index == len(records) - 1:
                    break
                raise ExposureError("torn record before end of journal")
            if record["v"] != 1 or record["seq"] != ledger.seq + 1 or record["op"] not in allowed:
                raise ExposureError("invalid journal sequence or version")
            try:
                if record["op"] == "resolve":
                    deal = ledger.deals.get(record["args"][1])
                    if deal is not None and deal.state == "begun":
                        deal.state = "unknown"
                        ledger._dirty_deals[record["args"][1]] = None
                emitted = getattr(ledger, record["op"])(*record["args"])
            except ExposureError as exc:
                raise ExposureError("invalid journal transition") from exc
            if emitted is None or json.dumps(emitted, sort_keys=True) != json.dumps(record, sort_keys=True):
                raise ExposureError("invalid journal transition")
        for identity, deal in ledger.deals.items():
            if deal.state == "begun":
                deal.state = "unknown"
                ledger._dirty_deals[identity] = None
        ledger._flush()
        ledger._replaying = False
        ledger._recovering = True
        return ledger
