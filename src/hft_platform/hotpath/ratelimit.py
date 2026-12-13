"""Fixed-size sliding-window rate limits for the compiled order path.

Both limiters mirror hft_platform.core.rate_limiter decision for decision
(RateLimiter and PerSymbolRateLimiter) but keep every timestamp in a
preallocated int64 ring, so a check is O(1) amortized with no allocation:

    global limiter      one ring of send timestamps, soft/hard thresholds
    per-symbol limiter  one ring per symbol slot, a symbol to slot table, and
                        an LRU list that reproduces the Python cardinality
                        bound and idle eviction

Timestamps and windows are int64 ticks in whatever monotone unit the caller
picks (nanoseconds or converted TSC); no float appears here. The Python
classes compare float seconds, the kernels compare integer ticks, so the two
agree everywhere except an exact window tie on a timestamp whose seconds
value is not exactly representable (see the parity tests).

Semantics reproduced from the Python limiters:

    * an entry is expired when now - ts > window (strict), pruned from the old end;
    * count >= hard is HARD, else count >= soft is SOFT, else OK; SOFT still admits;
    * a symbol with no slot is OK while fewer than max_symbols slots are in
      use, otherwise the least recently recorded slot is evicted when its newest
      timestamp has expired, and the check is HARD when no slot is free;
    * record on a new symbol at the symbol bound is refused and changes nothing;
    * every 100th record call first evicts every symbol whose window expired.

Deliberate differences, all fail-closed:

    * the Python deque is unbounded; a ring is not. A record that finds the ring
      full of live entries is refused without overwriting (admit never reaches
      this because it records only after a check that left count < hard <= ring);
      a configured hard threshold above the ring size is clamped to the ring size;
    * time never runs backward: a now below the last seen value is clamped to it,
      which keeps every ring and the LRU list sorted and is a no-op for a
      monotonic clock;
    * a symbol id outside the table is HARD on check and refused on record;
    * the ring size must be a power of two, otherwise every check is HARD.

Single owner: one thread calls these functions on a given state. The module is
unwired; nothing in the order path calls it yet.
"""

import numpy as np
from numba import njit

RL_OK = 0
RL_SOFT = 1
RL_HARD = 2
RL_DENIED_SYMBOL = 2
RL_DENIED_GLOBAL = 3

G_SOFT = 0
G_HARD = 1
G_WINDOW = 2
G_HEAD = 3
G_COUNT = 4
G_LAST = 5
G_HEADER = 8

S_SOFT = 0
S_HARD = 1
S_WINDOW = 2
S_MAXSYM = 3
S_NSYM = 4
S_CALLS = 5
S_OLD = 6
S_NEW = 7
S_FREE = 8
S_LAST = 9
S_WORDS = 16

SL_SYM = 0
SL_HEAD = 1
SL_COUNT = 2
SL_PREV = 3
SL_NEXT = 4
SL_LAST = 5
SL_WORDS = 8

EVICT_EVERY = 100


@njit(cache=True, nogil=True)
def global_configure(g, soft, hard, window):
    """Set the thresholds and the window (ticks); the ring contents are kept."""
    g[G_SOFT] = soft
    g[G_HARD] = hard
    g[G_WINDOW] = window


@njit(cache=True, nogil=True)
def global_reset(g):
    """Forget every recorded timestamp and the last seen time."""
    g[G_HEAD] = 0
    g[G_COUNT] = 0
    g[G_LAST] = 0


@njit(cache=True, nogil=True)
def global_check(g, now):
    """RL_OK, RL_SOFT or RL_HARD for one more send at now; prunes expired entries."""
    size = g.size - G_HEADER
    if size <= 0 or size & (size - 1):
        return RL_HARD
    mask = size - 1
    if now < g[G_LAST]:
        now = g[G_LAST]
    else:
        g[G_LAST] = now
    window = g[G_WINDOW]
    head = g[G_HEAD]
    count = g[G_COUNT]
    while count > 0 and now - g[G_HEADER + head] > window:
        head = (head + 1) & mask
        count -= 1
    g[G_HEAD] = head
    g[G_COUNT] = count
    if count >= min(g[G_HARD], size):
        return RL_HARD
    if count >= g[G_SOFT]:
        return RL_SOFT
    return RL_OK


@njit(cache=True, nogil=True)
def global_record(g, now):
    """Append one send at now; False (nothing changed) when the ring is full of live entries."""
    size = g.size - G_HEADER
    if size <= 0 or size & (size - 1):
        return False
    mask = size - 1
    if now < g[G_LAST]:
        now = g[G_LAST]
    else:
        g[G_LAST] = now
    window = g[G_WINDOW]
    head = g[G_HEAD]
    count = g[G_COUNT]
    while count > 0 and now - g[G_HEADER + head] > window:
        head = (head + 1) & mask
        count -= 1
    g[G_HEAD] = head
    g[G_COUNT] = count
    if count >= size:
        return False
    g[G_HEADER + ((head + count) & mask)] = now
    g[G_COUNT] = count + 1
    return True


@njit(cache=True, nogil=True)
def global_admit(g, now):
    """Check and, unless HARD, record: RL_OK or RL_SOFT admitted, RL_HARD refused and not recorded."""
    code = global_check(g, now)
    if code == RL_HARD:
        return RL_HARD
    if not global_record(g, now):
        return RL_HARD
    return code


@njit(cache=True, nogil=True)
def symbol_configure(hdr, soft, hard, window, max_symbols):
    """Set the per-symbol thresholds, window (ticks) and symbol bound; slots and rings are kept."""
    hdr[S_SOFT] = soft
    hdr[S_HARD] = hard
    hdr[S_WINDOW] = window
    hdr[S_MAXSYM] = max_symbols


@njit(cache=True, nogil=True)
def symbol_reset(hdr, slot_of, slots):
    """Drop every symbol: empty LRU list, every slot on the free list, no timestamps."""
    rows = slots.shape[0]
    hdr[S_NSYM] = 0
    hdr[S_CALLS] = 0
    hdr[S_OLD] = -1
    hdr[S_NEW] = -1
    hdr[S_LAST] = 0
    for i in range(slot_of.size):
        slot_of[i] = -1
    for i in range(rows):
        slots[i, SL_SYM] = -1
        slots[i, SL_HEAD] = 0
        slots[i, SL_COUNT] = 0
        slots[i, SL_PREV] = -1
        slots[i, SL_NEXT] = i + 1 if i + 1 < rows else -1
        slots[i, SL_LAST] = 0
    hdr[S_FREE] = 0 if rows > 0 else -1


@njit(cache=True, nogil=True)
def _unlink(hdr, slots, slot):
    prev = slots[slot, SL_PREV]
    nxt = slots[slot, SL_NEXT]
    if prev >= 0:
        slots[prev, SL_NEXT] = nxt
    else:
        hdr[S_OLD] = nxt
    if nxt >= 0:
        slots[nxt, SL_PREV] = prev
    else:
        hdr[S_NEW] = prev


@njit(cache=True, nogil=True)
def _push_newest(hdr, slots, slot):
    tail = hdr[S_NEW]
    slots[slot, SL_PREV] = tail
    slots[slot, SL_NEXT] = -1
    if tail >= 0:
        slots[tail, SL_NEXT] = slot
    else:
        hdr[S_OLD] = slot
    hdr[S_NEW] = slot


@njit(cache=True, nogil=True)
def _drop(hdr, slot_of, slots, slot):
    _unlink(hdr, slots, slot)
    slot_of[slots[slot, SL_SYM]] = -1
    slots[slot, SL_SYM] = -1
    slots[slot, SL_NEXT] = hdr[S_FREE]
    hdr[S_FREE] = slot
    hdr[S_NSYM] -= 1


@njit(cache=True, nogil=True)
def _prune(slots, ring, slot, now, window, mask):
    head = slots[slot, SL_HEAD]
    count = slots[slot, SL_COUNT]
    while count > 0 and now - ring[slot, head] > window:
        head = (head + 1) & mask
        count -= 1
    slots[slot, SL_HEAD] = head
    slots[slot, SL_COUNT] = count
    return count


@njit(cache=True, nogil=True)
def _evict_idle(hdr, slot_of, slots, now):
    window = hdr[S_WINDOW]
    while hdr[S_NSYM] > 0:
        oldest = hdr[S_OLD]
        if now - slots[oldest, SL_LAST] > window:
            _drop(hdr, slot_of, slots, oldest)
        else:
            break


@njit(cache=True, nogil=True)
def symbol_check(hdr, slot_of, slots, ring, sym, now):
    """RL_OK, RL_SOFT or RL_HARD for one more send on sym at now.

    Like PerSymbolRateLimiter.check this mutates: it prunes the symbol's own
    window and, for a symbol without a slot at the symbol bound, evicts the
    least recently recorded slot when that slot's newest timestamp expired.
    """
    size = ring.shape[1]
    if size <= 0 or size & (size - 1):
        return RL_HARD
    mask = size - 1
    if now < hdr[S_LAST]:
        now = hdr[S_LAST]
    else:
        hdr[S_LAST] = now
    window = hdr[S_WINDOW]
    if sym < 0 or sym >= slot_of.size:
        return RL_HARD
    slot = slot_of[sym]
    if slot < 0:
        bound = min(hdr[S_MAXSYM], slots.shape[0])
        used = hdr[S_NSYM]
        if used >= bound and used > 0:
            oldest = hdr[S_OLD]
            if now - slots[oldest, SL_LAST] > window:
                _drop(hdr, slot_of, slots, oldest)
        if hdr[S_NSYM] >= bound:
            return RL_HARD
        return RL_OK
    count = _prune(slots, ring, slot, now, window, mask)
    if count >= min(hdr[S_HARD], size):
        return RL_HARD
    if count >= hdr[S_SOFT]:
        return RL_SOFT
    return RL_OK


@njit(cache=True, nogil=True)
def symbol_record(hdr, slot_of, slots, ring, sym, now):
    """Append one send for sym at now; False when refused (symbol bound, full ring, bad symbol id).

    The call counter advances and the periodic idle eviction runs before the
    refusal tests, exactly as in PerSymbolRateLimiter.record.
    """
    size = ring.shape[1]
    if size <= 0 or size & (size - 1):
        return False
    mask = size - 1
    if now < hdr[S_LAST]:
        now = hdr[S_LAST]
    else:
        hdr[S_LAST] = now
    calls = hdr[S_CALLS] + 1
    hdr[S_CALLS] = calls
    if calls % EVICT_EVERY == 0:
        _evict_idle(hdr, slot_of, slots, now)
    if sym < 0 or sym >= slot_of.size:
        return False
    slot = slot_of[sym]
    if slot < 0:
        if hdr[S_NSYM] >= min(hdr[S_MAXSYM], slots.shape[0]):
            return False
        slot = hdr[S_FREE]
        if slot < 0:
            return False
        hdr[S_FREE] = slots[slot, SL_NEXT]
        slots[slot, SL_SYM] = sym
        slots[slot, SL_HEAD] = 0
        slots[slot, SL_COUNT] = 0
        slot_of[sym] = slot
        hdr[S_NSYM] += 1
        _push_newest(hdr, slots, slot)
    else:
        if _prune(slots, ring, slot, now, hdr[S_WINDOW], mask) >= size:
            return False
        _unlink(hdr, slots, slot)
        _push_newest(hdr, slots, slot)
    count = slots[slot, SL_COUNT]
    ring[slot, (slots[slot, SL_HEAD] + count) & mask] = now
    slots[slot, SL_COUNT] = count + 1
    slots[slot, SL_LAST] = now
    return True


@njit(cache=True, nogil=True)
def symbol_admit(hdr, slot_of, slots, ring, sym, now):
    """Check and, unless HARD, record: RL_OK or RL_SOFT admitted, RL_HARD refused and not recorded."""
    code = symbol_check(hdr, slot_of, slots, ring, sym, now)
    if code == RL_HARD:
        return RL_HARD
    if not symbol_record(hdr, slot_of, slots, ring, sym, now):
        return RL_HARD
    return code


@njit(cache=True, nogil=True)
def admit_order(g, hdr, slot_of, slots, ring, sym, now):
    """Order-path admission in the adapter's order: symbol check, global check, then both records.

    Returns RL_OK, RL_SOFT (either limiter is past its soft threshold, order
    admitted and both windows recorded), RL_DENIED_SYMBOL or RL_DENIED_GLOBAL
    (nothing recorded; the symbol check's pruning and eviction still happened,
    as in the Python path). Should a record be refused after both checks passed,
    which a single owner cannot reach, the order is denied and any record already
    made stays, so the windows over- rather than under-count.
    """
    symbol_code = symbol_check(hdr, slot_of, slots, ring, sym, now)
    if symbol_code == RL_HARD:
        return RL_DENIED_SYMBOL
    global_code = global_check(g, now)
    if global_code == RL_HARD:
        return RL_DENIED_GLOBAL
    if not global_record(g, now):
        return RL_DENIED_GLOBAL
    if not symbol_record(hdr, slot_of, slots, ring, sym, now):
        return RL_DENIED_SYMBOL
    if symbol_code == RL_SOFT or global_code == RL_SOFT:
        return RL_SOFT
    return RL_OK


def _ring_size(capacity: int) -> int:
    if capacity < 1:
        raise ValueError(f"ring capacity must be positive, got {capacity}")
    return 1 << (capacity - 1).bit_length()


def new_global_state(soft: int, hard: int, window: int, capacity: int | None = None) -> np.ndarray:
    """Allocate one global limiter: header words then a ring of the next power of two >= capacity.

    capacity defaults to hard; window is in the caller's tick unit. Raises
    ValueError for non-positive thresholds, a negative window, or a hard
    threshold above the ring size.
    """
    if soft < 1 or hard < 1 or window < 0:
        raise ValueError(f"invalid limits soft={soft} hard={hard} window={window}")
    size = _ring_size(hard if capacity is None else capacity)
    if hard > size:
        raise ValueError(f"hard threshold {hard} exceeds ring size {size}")
    g = np.zeros(G_HEADER + size, dtype=np.int64)
    global_configure(g, soft, hard, window)
    return g


class SymbolRateState:
    """Arrays of one per-symbol limiter; pass them to the symbol_* kernels in this order."""

    __slots__ = ("hdr", "slot_of", "slots", "ring")

    def __init__(self, hdr: np.ndarray, slot_of: np.ndarray, slots: np.ndarray, ring: np.ndarray) -> None:
        self.hdr = hdr
        self.slot_of = slot_of
        self.slots = slots
        self.ring = ring

    def arrays(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        return self.hdr, self.slot_of, self.slots, self.ring


def new_symbol_state(
    soft: int,
    hard: int,
    window: int,
    max_symbols: int,
    universe: int,
    capacity: int | None = None,
) -> SymbolRateState:
    """Allocate a per-symbol limiter for symbol ids 0..universe-1 with max_symbols slots.

    Each slot owns a ring of the next power of two >= capacity (default hard).
    Raises ValueError for non-positive thresholds, a negative window or symbol
    bound, an empty universe, or a hard threshold above the ring size.
    """
    if soft < 1 or hard < 1 or window < 0 or max_symbols < 0 or universe < 1:
        raise ValueError(
            f"invalid limits soft={soft} hard={hard} window={window} max_symbols={max_symbols} universe={universe}"
        )
    size = _ring_size(hard if capacity is None else capacity)
    if hard > size:
        raise ValueError(f"hard threshold {hard} exceeds ring size {size}")
    hdr = np.zeros(S_WORDS, dtype=np.int64)
    slot_of = np.full(universe, -1, dtype=np.int64)
    slots = np.zeros((max_symbols, SL_WORDS), dtype=np.int64)
    ring = np.zeros((max_symbols, size), dtype=np.int64)
    symbol_configure(hdr, soft, hard, window, max_symbols)
    symbol_reset(hdr, slot_of, slots)
    return SymbolRateState(hdr, slot_of, slots, ring)
