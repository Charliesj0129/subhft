"""Off-hot-path mirror that replays the kernel ledger journal into a PendingExposureLedger.

The kernel journal (shared record spec, one 64-byte cache line per record) is a
ring of 8 little-endian int64 words:

    w0 seq        strictly increasing from 1 per journal epoch, 0 = empty slot
    w1 op         Op, 1..17
    w2 order_id   kernel-issued, monotonic, 0 for non-order ops
    w3 packed     strategy_idx << 32 | symbol_idx << 16 | side (0 BUY, 1 SELL);
                  CHECKPOINT: the state checksum
    w4 qty        signed; CHECKPOINT: the writer's ledger state sequence
    w5 price      scaled x10000; deal ops: the deal id (see below)
    w6 ts_ns      writer clock
    w7 commit     w0 XOR 0x5A5A5A5A5A5A5A5A, stored last; any other value is torn

The record for seq s lives in slot (s - 1) % capacity, so the ring starts at slot 0
and wraps. The mirror only ever reads the source; it takes no lock and never writes
the ring, so it cannot block or slow the producer. Each drain() call applies at most
max_records records (and, with budget_ns, stops after that much time) and returns,
so a caller that shares an event loop or the GIL with the mirror gets control back
after a bounded amount of work; drain_tick is the event-loop timer entry point.
A HotpathJournal ring is read with RingJournalSource(journal.recs).

How a record becomes a ledger call (the interpretation of the spec's generic words,
kept in one table so a spec change is a local edit):

    ADMIT           admit((account, strategy, symbol, side), qty, limits); the kernel
                    order_id is mapped to the ledger's own issued id
    MARK_SENT       mark_sent
    REJECT_UNSENT   reject_unsent
    ACK             ack(cumulative=qty), qty -1 = no cumulative reported
    TERMINAL        terminal(cumulative=qty), qty -1 = cumulative unknown
    OBSERVE_DEAL    observe_deal(deal, qty); deal id = w5
    BEGIN_APPLY     begin_apply(deal); deal id = w5
    FINISH_APPLY    finish_apply(deal, incident); deal id = w5
    FAIL_APPLY      fail_apply(deal, incident); deal id = w5
    ORPHAN          orphan(account, symbol, deal, qty); deal id = w5; symbol_idx
                    0xFFFF means the symbol is unknown
    RESOLVE         resolve(deal, incident, applied = qty == 1); deal id = w5
    FREEZE          the mirror freezes symbol_idx: a later ADMIT on it is a mismatch
    UNFREEZE        the mirror unfreezes symbol_idx
    ABORT_UNCALLED  reject_unsent while reserved, else terminal(cumulative=0)
    SEED_POSITION   set_strategy_position and set_position with qty
    CHECKPOINT      compare w3 with ledger_checksum.state_checksum of the mirror
                    state and w4 with the mirror's state sequence
    EPOCH_START     marker, valid only as seq 1

The mirror's state sequence counts applied records except CHECKPOINT and EPOCH_START,
so the kernel ledger must number its state transitions the same way. The account is
fixed by MirrorConfig (one account; multi-account is refused at admission upstream).
Admission limits come from MirrorConfig and reduce_only is not replayed: a reducing
order that the kernel admitted under reduce_only also passes the plain limit check.

A ledger call that returns None (an idempotent duplicate) is not a mismatch; the
CHECKPOINT comparison catches any real divergence. A ledger call that raises
ExposureError (including ExposureLimitError on ADMIT) for a committed record is a
decision mismatch.

HALT policy. Exactly one HaltRequest is built per epoch, on the first failure, and
the mirror then stops consuming. Reasons: divergence (checksum or state sequence
differs at a CHECKPOINT), gap (a sequence skipped, a hole in the ring, or the writer
lapped the reader), reorder (a sequence arrived out of order or twice), torn_middle
(a record whose commit word is invalid while later records are committed),
torn_tail (an invalid tail record that stayed invalid for torn_tail_grace_ns),
unknown_op, decision_mismatch, bad_record (malformed fields, unknown index, order
id not monotonic). The request goes to the injected on_halt callback (the StormGuard
trigger in production wiring); a callback that raises is logged and retried at the
next drain() until it returns once. A metric and a structlog error accompany it.
rearm() is the automatic-recovery hook that starts a fresh epoch.

Lag is exported after every drain: records behind (committed records the mirror has
not applied, found by galloping probes, O(log capacity)) and nanoseconds behind (the
clock minus the writer ts_ns of the oldest unapplied record). The clock and the
journal ts_ns must share a time domain. The two values are written to the existing
bus_consumer_lag gauge under consumers ledger_mirror and ledger_mirror_ns; the HALT
sets circuit_breaker_state{component="ledger_mirror"} to 1.
"""

from __future__ import annotations

import struct
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Final

import structlog

from hft_platform.core import timebase
from hft_platform.observability.metrics import get_metrics
from hft_platform.risk.ledger_checksum import SIDE_BUY, SIDE_SELL, state_checksum, to_unsigned64
from hft_platform.risk.pending_exposure import ExposureError, PendingExposureLedger

logger = structlog.get_logger(__name__)

RECORD: Final = struct.Struct("<8q")
RECORD_BYTES: Final = RECORD.size
COMMIT_XOR: Final = 0x5A5A5A5A5A5A5A5A
UNKNOWN_IDX: Final = 0xFFFF
LOOKAHEAD: Final = 8
READ_RETRIES: Final = 3
DEFAULT_BATCH: Final = 256
TIMER_MAX_RECORDS: Final = 16
TIMER_BUDGET_NS: Final = 500_000
DEFAULT_TORN_TAIL_GRACE_NS: Final = 1_000_000_000
SIDE_NAMES: Final = ("BUY", "SELL")
METRIC_COMPONENT: Final = "ledger_mirror"
LAG_RECORDS_CONSUMER: Final = "ledger_mirror"
LAG_NS_CONSUMER: Final = "ledger_mirror_ns"

REASON_DIVERGENCE: Final = "divergence"
REASON_GAP: Final = "gap"
REASON_REORDER: Final = "reorder"
REASON_TORN_MIDDLE: Final = "torn_middle"
REASON_TORN_TAIL: Final = "torn_tail"
REASON_UNKNOWN_OP: Final = "unknown_op"
REASON_DECISION_MISMATCH: Final = "decision_mismatch"
REASON_BAD_RECORD: Final = "bad_record"

_IDLE: Final = 0
_APPLIED: Final = 1
_STOP: Final = 2


class Op(IntEnum):
    ADMIT = 1
    MARK_SENT = 2
    REJECT_UNSENT = 3
    ACK = 4
    TERMINAL = 5
    OBSERVE_DEAL = 6
    BEGIN_APPLY = 7
    FINISH_APPLY = 8
    FAIL_APPLY = 9
    ORPHAN = 10
    RESOLVE = 11
    FREEZE = 12
    UNFREEZE = 13
    ABORT_UNCALLED = 14
    SEED_POSITION = 15
    CHECKPOINT = 16
    EPOCH_START = 17


_NON_STATE_OPS: Final = frozenset({Op.CHECKPOINT, Op.EPOCH_START})


class _BadRecord(Exception):
    pass


class _Mismatch(Exception):
    pass


class _Divergence(Exception):
    pass


def pack_scope(strategy_idx: int, symbol_idx: int, side: int) -> int:
    """Return the w3 word for an order-scoped record."""
    if not (0 <= strategy_idx <= 0xFFFF and 0 <= symbol_idx <= 0xFFFF and side in (0, 1)):
        raise ValueError("scope fields out of range")
    return (strategy_idx << 32) | (symbol_idx << 16) | side


def encode_record(
    seq: int, op: int, order_id: int = 0, packed: int = 0, qty: int = 0, price: int = 0, ts_ns: int = 0
) -> bytes:
    """Return the 64-byte record with its commit word, for writers and tests."""
    return RECORD.pack(seq, op, order_id, packed, qty, price, ts_ns, seq ^ COMMIT_XOR)


def is_committed(words: tuple[int, ...]) -> bool:
    return words[7] == words[0] ^ COMMIT_XOR


class RingJournalSource:
    """Read-only view of a journal ring held in memory or in an mmap.

    buffer is any object exposing a byte buffer: bytearray, bytes, memoryview or
    mmap.mmap. The slot count is len(buffer) // 64. read never writes. A slot is
    read twice and returned only when both reads agree, so a record the writer is
    storing at that instant is reported as None (in flight) rather than half old
    and half new.
    """

    __slots__ = ("_view", "capacity")

    def __init__(self, buffer: Any) -> None:
        view = memoryview(buffer)
        if view.format != "B":
            view = view.cast("B")
        capacity = view.nbytes // RECORD_BYTES
        if capacity < 2:
            raise ValueError("journal ring needs at least 2 slots")
        self._view = view
        self.capacity = capacity

    def read(self, position: int) -> tuple[int, ...] | None:
        """Return the 8 words at 0-based position (seq - 1), or None while unstable."""
        offset = (position % self.capacity) * RECORD_BYTES
        view = self._view
        for _ in range(READ_RETRIES):
            first = RECORD.unpack_from(view, offset)
            if RECORD.unpack_from(view, offset) == first:
                return first
        return None

    def close(self) -> None:
        """Release the buffer export so an mmap can be closed."""
        self._view.release()


@dataclass(frozen=True, slots=True)
class MirrorConfig:
    """Index tables and admission limits the mirror needs to name ledger scopes.

    strategies[i] and symbols[i] give the ledger names for journal index i.
    account_limit and strategy_limit apply to every (strategy, symbol) unless
    limit_overrides maps (strategy_idx, symbol_idx) to its own pair.
    """

    account: str
    strategies: tuple[str, ...]
    symbols: tuple[str, ...]
    account_limit: int
    strategy_limit: int
    limit_overrides: Mapping[tuple[int, int], tuple[int, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.account or not self.strategies or not self.symbols:
            raise ValueError("account, strategies and symbols are required")
        if any(not name for name in self.strategies + self.symbols):
            raise ValueError("names must be non-empty")
        if len(self.strategies) >= UNKNOWN_IDX or len(self.symbols) >= UNKNOWN_IDX:
            raise ValueError("too many indexes for 16-bit fields")

    def limits(self, strategy_idx: int, symbol_idx: int) -> tuple[int, int]:
        return self.limit_overrides.get((strategy_idx, symbol_idx), (self.account_limit, self.strategy_limit))


@dataclass(frozen=True, slots=True)
class HaltRequest:
    """What the mirror asks the owner of trading state to do."""

    reason: str
    detail: str
    seq: int
    ts_ns: int


class LedgerMirror:
    """Replay committed journal records into a ledger and verify every CHECKPOINT.

    Not thread safe: call drain from one thread or task. The mirror never writes the
    source. After a HALT it stops consuming until rearm.
    """

    def __init__(
        self,
        source: RingJournalSource,
        config: MirrorConfig,
        on_halt: Callable[[HaltRequest], None],
        *,
        ledger_capacities: Mapping[str, int] | None = None,
        clock: Callable[[], int] = timebase.now_ns,
        metrics: Callable[[], Any] = get_metrics,
        torn_tail_grace_ns: int = DEFAULT_TORN_TAIL_GRACE_NS,
    ) -> None:
        self._source = source
        self._config = config
        self._on_halt = on_halt
        self._capacities = dict(ledger_capacities or {})
        self._clock = clock
        self._metrics = metrics
        self._grace_ns = torn_tail_grace_ns
        self._handlers: dict[int, Callable[[tuple[int, ...]], None]] = {
            Op.ADMIT: self._admit,
            Op.MARK_SENT: self._mark_sent,
            Op.REJECT_UNSENT: self._reject_unsent,
            Op.ACK: self._ack,
            Op.TERMINAL: self._terminal,
            Op.OBSERVE_DEAL: self._observe_deal,
            Op.BEGIN_APPLY: self._begin_apply,
            Op.FINISH_APPLY: self._finish_apply,
            Op.FAIL_APPLY: self._fail_apply,
            Op.ORPHAN: self._orphan,
            Op.RESOLVE: self._resolve,
            Op.FREEZE: self._freeze,
            Op.UNFREEZE: self._unfreeze,
            Op.ABORT_UNCALLED: self._abort_uncalled,
            Op.SEED_POSITION: self._seed_position,
            Op.CHECKPOINT: self._checkpoint,
            Op.EPOCH_START: self._epoch_start,
        }
        self.checkpoints_verified = 0
        self.skipped_reclaimed = 0
        self.lag_records = 0
        self.lag_ns = 0
        self._reset()

    def _reset(self) -> None:
        self._ledger = PendingExposureLedger(**self._capacities)
        self._expected = 1
        self._applied_seq = 0
        self._state_seq = 0
        self._orders: dict[int, tuple[str, str, str, str, int]] = {}
        self._last_order_id = 0
        self._seeded: set[tuple[int, int]] = set()
        self._frozen: set[int] = set()
        self._halt: HaltRequest | None = None
        self._halt_delivered = False
        self._torn_since: int | None = None
        self._prune_at = 2 * self._ledger.order_capacity

    @property
    def halted(self) -> bool:
        return self._halt is not None

    @property
    def halt_request(self) -> HaltRequest | None:
        return self._halt

    @property
    def applied_seq(self) -> int:
        """Journal sequence of the last record applied in this epoch, 0 before any."""
        return self._applied_seq

    @property
    def state_seq(self) -> int:
        return self._state_seq

    @property
    def tracked_orders(self) -> int:
        return len(self._orders)

    @property
    def ledger(self) -> PendingExposureLedger:
        return self._ledger

    def rearm(self, source: RingJournalSource | None = None) -> None:
        """Start a fresh epoch: new ledger, sequence 1 expected, HALT latch cleared.

        The automatic recovery path calls this after the broker snapshots have been
        accepted as truth; the mirror never rearms itself.
        """
        if source is not None:
            self._source = source
        self._reset()
        self._publish(0, 0)
        self._set_breaker(0)

    def drain(self, max_records: int = DEFAULT_BATCH, *, budget_ns: int | None = None) -> int:
        """Apply up to max_records committed records and return how many were applied.

        budget_ns, when given, also stops the call once that much monotonic time
        has passed after a record was applied, so one call costs about one
        record more than the budget whatever max_records is.
        """
        if max_records < 1:
            raise ValueError("max_records must be positive")
        if budget_ns is not None and budget_ns < 1:
            raise ValueError("budget_ns must be positive")
        if self._halt is not None and not self._halt_delivered:
            self._deliver_halt()
        applied = 0
        if self._halt is None:
            deadline = None if budget_ns is None else time.perf_counter_ns() + budget_ns
            while applied < max_records:
                status = self._step()
                if status != _APPLIED:
                    break
                applied += 1
                if deadline is not None and time.perf_counter_ns() >= deadline:
                    break
        self._update_lag()
        return applied

    def drain_tick(self) -> int:
        """Event-loop timer entry: drain(TIMER_MAX_RECORDS, budget_ns=TIMER_BUDGET_NS).

        No IO except structlog and metric updates; a call applies at most 16
        records and stops early after 0.5 ms. The timer period times 16 must
        stay above the journal's peak record rate, or the writer laps the
        mirror (ring capacity records behind) and the mirror HALTs with gap.
        """
        return self.drain(TIMER_MAX_RECORDS, budget_ns=TIMER_BUDGET_NS)

    def _step(self) -> int:
        expected = self._expected
        source = self._source
        words = source.read(expected - 1)
        if words is None:
            return self._in_flight(expected)
        seq = words[0]
        if seq == 0:
            self._torn_since = None
            return self._hole_check(expected)
        if is_committed(words):
            if seq == expected:
                self._torn_since = None
                self._apply(words)
                return _STOP if self._halt is not None else _APPLIED
            if seq == expected - source.capacity:
                self._torn_since = None
                return self._hole_check(expected)
            if seq > expected:
                self._jump(expected, seq)
            else:
                self._halt_now(REASON_REORDER, f"record seq {seq} where {expected} was expected", expected)
            return _STOP
        return self._torn(expected)

    def _committed_at(self, expected: int, offset: int) -> bool:
        words = self._source.read(expected - 1 + offset)
        return words is not None and is_committed(words) and words[0] == expected + offset

    def _hole_check(self, expected: int) -> int:
        if not self._committed_at(expected, 1):
            return _IDLE
        if self._committed_at(expected, 0):
            return _IDLE
        self._halt_now(REASON_GAP, f"slot for seq {expected} is empty but seq {expected + 1} is committed", expected)
        return _STOP

    def _jump(self, expected: int, seq: int) -> None:
        for offset in range(1, LOOKAHEAD + 1):
            words = self._source.read(expected - 1 + offset)
            if words is not None and is_committed(words) and words[0] == expected:
                self._halt_now(REASON_REORDER, f"seq {seq} arrived before seq {expected}", expected)
                return
        self._halt_now(REASON_GAP, f"seq {seq} found where {expected} was expected", expected)

    def _torn(self, expected: int) -> int:
        for offset in range(1, LOOKAHEAD + 1):
            if self._committed_at(expected, offset):
                if self._committed_at(expected, 0):
                    return _IDLE
                self._halt_now(
                    REASON_TORN_MIDDLE,
                    f"record seq {expected} has an invalid commit word but seq {expected + offset} is committed",
                    expected,
                )
                return _STOP
        return self._in_flight(expected)

    def _in_flight(self, expected: int) -> int:
        now = self._clock()
        since = self._torn_since
        if since is None:
            self._torn_since = now
            return _IDLE
        if now - since >= self._grace_ns:
            self._halt_now(
                REASON_TORN_TAIL,
                f"record seq {expected} stayed uncommitted for {now - since} ns",
                expected,
            )
            return _STOP
        return _IDLE

    def _apply(self, words: tuple[int, ...]) -> None:
        seq, op = words[0], words[1]
        handler = self._handlers.get(op)
        if handler is None:
            self._halt_now(REASON_UNKNOWN_OP, f"unknown op {op} at seq {seq}", seq)
            return
        try:
            handler(words)
        except _Divergence as exc:
            self._halt_now(REASON_DIVERGENCE, str(exc), seq)
        except _BadRecord as exc:
            self._halt_now(REASON_BAD_RECORD, str(exc), seq)
        except (_Mismatch, ExposureError) as exc:
            self._halt_now(REASON_DECISION_MISMATCH, f"op {op} at seq {seq}: {exc}", seq)
        else:
            self._expected = seq + 1
            self._applied_seq = seq
            if op not in _NON_STATE_OPS:
                self._state_seq += 1

    def _halt_now(self, reason: str, detail: str, seq: int) -> None:
        if self._halt is not None:
            return
        self._halt = HaltRequest(reason, detail, seq, self._clock())
        logger.error("ledger_mirror_halt", reason=reason, detail=detail, seq=seq, applied_seq=self._applied_seq)
        self._set_breaker(1)
        self._deliver_halt()

    def _deliver_halt(self) -> None:
        request = self._halt
        if request is None:
            return
        try:
            self._on_halt(request)
        except Exception as exc:
            logger.error("ledger_mirror_halt_callback_failed", reason=request.reason, error=type(exc).__name__)
            return
        self._halt_delivered = True

    def _set_breaker(self, value: int) -> None:
        metrics = self._metrics()
        if metrics is not None:
            metrics.circuit_breaker_state.labels(component=METRIC_COMPONENT).set(value)

    def _publish(self, records: int, ns: int) -> None:
        self.lag_records = records
        self.lag_ns = ns
        metrics = self._metrics()
        if metrics is not None:
            metrics.bus_consumer_lag.labels(consumer=LAG_RECORDS_CONSUMER).set(records)
            metrics.bus_consumer_lag.labels(consumer=LAG_NS_CONSUMER).set(ns)

    def _records_ahead(self) -> int:
        capacity = self._source.capacity
        if not self._committed_at(self._expected, 0):
            return 0
        low = 0
        high = 1
        while high < capacity and self._committed_at(self._expected, high):
            low = high
            high <<= 1
        high = min(high, capacity)
        while high - low > 1:
            middle = (low + high) >> 1
            if self._committed_at(self._expected, middle):
                low = middle
            else:
                high = middle
        return low + 1

    def _update_lag(self) -> None:
        ahead = self._records_ahead()
        if not ahead:
            self._publish(0, 0)
            return
        words = self._source.read(self._expected - 1)
        ns = max(0, self._clock() - words[6]) if words is not None else 0
        self._publish(ahead, ns)

    def _scope(self, packed: int, *, allow_unknown_symbol: bool = False) -> tuple[int, int, int]:
        strategy_idx = (packed >> 32) & 0xFFFF
        symbol_idx = (packed >> 16) & 0xFFFF
        side = packed & 0xFFFF
        if packed < 0 or packed >> 48 or side > 1:
            raise _BadRecord(f"malformed scope word {packed:#x}")
        if strategy_idx >= len(self._config.strategies):
            raise _BadRecord(f"unknown strategy index {strategy_idx}")
        if symbol_idx >= len(self._config.symbols) and not (allow_unknown_symbol and symbol_idx == UNKNOWN_IDX):
            raise _BadRecord(f"unknown symbol index {symbol_idx}")
        return strategy_idx, symbol_idx, side

    def _key(self, order_id: int) -> tuple[str, str, str, str, int] | None:
        key = self._orders.get(order_id)
        if key is None:
            if 0 < order_id <= self._last_order_id:
                self.skipped_reclaimed += 1
                return None
            raise _BadRecord(f"unknown order id {order_id}")
        return key

    @staticmethod
    def _deal(words: tuple[int, ...]) -> str:
        if words[5] <= 0:
            raise _BadRecord("deal id must be positive")
        return f"d{words[5]}"

    def _incident(self, deal_id: str) -> int:
        deal = self._ledger.deals.get(deal_id)
        return deal.incident if deal is not None else 0

    def _admit(self, words: tuple[int, ...]) -> None:
        order_id, packed, qty = words[2], words[3], words[4]
        strategy_idx, symbol_idx, side = self._scope(packed)
        if order_id <= self._last_order_id:
            raise _BadRecord(f"order id {order_id} not above {self._last_order_id}")
        if symbol_idx in self._frozen:
            raise _Mismatch("admission on a symbol the journal froze")
        config = self._config
        scope = (config.account, config.strategies[strategy_idx], config.symbols[symbol_idx], SIDE_NAMES[side])
        account_limit, strategy_limit = config.limits(strategy_idx, symbol_idx)
        record = self._ledger.admit(scope, qty, account_limit, strategy_limit, False)
        self._orders[order_id] = (*scope, record["order_id"])
        self._last_order_id = order_id
        if len(self._orders) > self._prune_at:
            live = self._ledger.orders
            self._orders = {kernel: key for kernel, key in self._orders.items() if key in live}

    def _mark_sent(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        if key is not None:
            self._ledger.mark_sent(key)

    def _reject_unsent(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        if key is not None:
            self._ledger.reject_unsent(key)

    def _ack(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        if key is not None:
            self._ledger.ack(key, None, words[4] if words[4] >= 0 else None, None)

    def _terminal(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        if key is not None:
            self._ledger.terminal(key, words[4] if words[4] >= 0 else None)

    def _observe_deal(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        deal_id = self._deal(words)
        if key is not None:
            self._ledger.observe_deal(key, deal_id, words[4])

    def _begin_apply(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        deal_id = self._deal(words)
        if key is not None:
            self._ledger.begin_apply(key, deal_id)

    def _finish_apply(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        deal_id = self._deal(words)
        if key is not None:
            self._ledger.finish_apply(key, deal_id, self._incident(deal_id))

    def _fail_apply(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        deal_id = self._deal(words)
        if key is not None:
            self._ledger.fail_apply(key, deal_id, self._incident(deal_id))

    def _orphan(self, words: tuple[int, ...]) -> None:
        _, symbol_idx, _ = self._scope(words[3], allow_unknown_symbol=True)
        symbol = None if symbol_idx == UNKNOWN_IDX else self._config.symbols[symbol_idx]
        self._ledger.orphan(self._config.account, symbol, self._deal(words), words[4])

    def _resolve(self, words: tuple[int, ...]) -> None:
        if words[4] not in (0, 1):
            raise _BadRecord("resolve outcome must be 0 or 1")
        key = self._key(words[2])
        deal_id = self._deal(words)
        if key is None:
            return
        incident = self._incident(deal_id)
        deal = self._ledger.deals.get(deal_id)
        if deal is not None and deal.state == "begun":
            self._ledger.mark_unknown(key, deal_id, incident)
        self._ledger.resolve(key, deal_id, incident, words[4] == 1)

    def _freeze(self, words: tuple[int, ...]) -> None:
        self._frozen.add(self._scope(words[3])[1])

    def _unfreeze(self, words: tuple[int, ...]) -> None:
        self._frozen.discard(self._scope(words[3])[1])

    def _abort_uncalled(self, words: tuple[int, ...]) -> None:
        key = self._key(words[2])
        if key is None:
            return
        order = self._ledger.orders.get(key)
        if order is not None and order.state == "reserved":
            self._ledger.reject_unsent(key)
        else:
            self._ledger.terminal(key, 0)

    def _seed_position(self, words: tuple[int, ...]) -> None:
        strategy_idx, symbol_idx, _ = self._scope(words[3])
        config = self._config
        strategy, symbol = config.strategies[strategy_idx], config.symbols[symbol_idx]
        self._ledger.set_strategy_position(strategy, symbol, words[4])
        self._ledger.set_position(config.account, strategy, symbol, words[4])
        self._seeded.add((strategy_idx, symbol_idx))

    def _checkpoint(self, words: tuple[int, ...]) -> None:
        if words[4] != self._state_seq:
            raise _Divergence(f"state seq writer={words[4]} mirror={self._state_seq}")
        mine = self._state_checksum()
        if mine != words[3]:
            writer = to_unsigned64(words[3])
            raise _Divergence(f"checksum writer={writer:#018x} mirror={to_unsigned64(mine):#018x}")
        self.checkpoints_verified += 1

    def _epoch_start(self, words: tuple[int, ...]) -> None:
        if words[0] != 1:
            raise _BadRecord(f"EPOCH_START at seq {words[0]}")

    def _state_checksum(self) -> int:
        config = self._config
        ledger = self._ledger
        positions: dict[tuple[int, int], int] = {}
        buckets: dict[tuple[int, int, int], tuple[int, int]] = {}
        for strategy_idx, symbol_idx in self._seeded:
            strategy, symbol = config.strategies[strategy_idx], config.symbols[symbol_idx]
            positions[(strategy_idx, symbol_idx)] = ledger.position(config.account, strategy, symbol)
            buckets[(strategy_idx, symbol_idx, SIDE_BUY)] = ledger.sums(config.account, strategy, symbol, "BUY")
            buckets[(strategy_idx, symbol_idx, SIDE_SELL)] = ledger.sums(config.account, strategy, symbol, "SELL")
        return state_checksum(positions, buckets)
