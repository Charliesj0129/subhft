"""Unwired single-owner NEW-order admission gate: dedup watermark, open-key table, exposure.

Replaces the dispatch_new prototype, which wrote symbol 0 / BUY into every
command, priced notional without the contract multiplier, and kept every
reserved key forever. One owner serializes all calls; nothing in the order path
calls this module yet, and it is not a substitute for GatewayService, broker
dispatch, recovery or the production risk validators.

Identity and dedup. An order is (src, intent_id): src is a source index below
wm.size and intent_id is a positive id below 2**62 that each source issues in
strictly increasing order. Two structures answer "was this seen":

    wm    one watermark per source, the highest intent_id ever admitted
    tab   a fixed table of the orders still open, released on terminal feedback

admit_new refuses every intent_id at or below its source's watermark, so an id
that was admitted once is never admitted again, before and after the terminal
that closes it. The open table is what releases exposure: it holds the notional
reserved for each open order and gives it back exactly once.

The open table is two-choice bucketed hashing: a key lives in one of 2 buckets
of 8 slots, found by scanning at most 16 slots, inserted into the first free
slot, and cleared in place, so there are no tombstones, no shifting and no
unbounded probe. A key whose two buckets are both full is refused (capacity)
even when other slots are free; nothing is evicted or overwritten.

Exposure. Notional is price * qty * multiplier, with price scaled int x10000
and multiplier in currency per point (TMF 10, MTX 50, TX 200). The check
divides before it multiplies, so no step overflows int64. st[ST_EXPOSURE] may be
seeded with an existing baseline; releases give back only what admissions added.

Restart. Watermarks must be seeded from the durable issuance watermark before a
restarted process admits anything, otherwise an old id would be admitted again.

check_or_reserve and its constants below are the older reserve-only primitive
that never releases a key. They remain for the offline shadow and latency
scripts and are not used by the gate.
"""

import numpy as np
from numba import njit

from hft_platform.hotpath.kernel import write_cmd
from hft_platform.hotpath.layout import OP_NEW, SIDE_BUY, SIDE_SELL

RESERVED = 0
DUPLICATE = 1
CAPACITY = 2
INVALID_KEY = 3
MAX_PROBES = 128

ADMITTED = 0
REFUSED_INVALID = 1
REFUSED_HALT = 2
REFUSED_RISK = 3
REFUSED_DUPLICATE = 4
REFUSED_LIMIT = 5
REFUSED_CAPACITY = 6
REFUSED_RING_FULL = 7

RELEASED = 0
NOT_OPEN = 1
CORRUPT = 2

T_ID = 0
T_SRC = 1
T_NOTIONAL = 2
T_ROWS = 3
BUCKET = 8
MIN_TABLE = 2 * BUCKET

ST_EXPOSURE = 0
ST_OPEN = 1
ST_STRAY = 2
ST_ADMITTED = 3
ST_WORDS = 8

MAX_INTENT_ID = (1 << 62) - 1
MAX_SOURCES = 1 << 20
INT64_MAX = (1 << 63) - 1


@njit(cache=True, nogil=True, inline="always")
def check_or_reserve(keys, key):
    if key <= 0:
        return INVALID_KEY
    if keys.size == 0:
        return CAPACITY
    index = key % keys.size
    for _ in range(min(keys.size, MAX_PROBES)):
        old = keys[index]
        if old == key:
            return DUPLICATE
        if old == 0:
            keys[index] = key
            return RESERVED
        index += 1
        if index == keys.size:
            index = 0
    return CAPACITY


@njit(cache=True, nogil=True)
def open_buckets(cap, src, intent_id):
    """First slot of the two candidate buckets of (src, intent_id) in a table of cap slots."""
    mask = (cap >> 3) - 1
    first = (intent_id + src * 0x9E3779B1) & mask
    mixed = (((intent_id & 0x7FFFFFFF) * 0x9E3779B1 + src * 0x85EBCA6B) >> 16) & mask
    if mixed == 0:
        mixed = 1
    return first << 3, (first ^ mixed) << 3


@njit(cache=True, nogil=True)
def open_find(tab, src, intent_id):
    """Slot index of the open order (src, intent_id), or -1."""
    first, second = open_buckets(tab.shape[1], src, intent_id)
    for base in (first, second):
        for i in range(base, base + BUCKET):
            if tab[T_ID, i] == intent_id and tab[T_SRC, i] == src:
                return i
    return -1


@njit(cache=True, nogil=True)
def open_insert(tab, src, intent_id, notional):
    """Place (src, intent_id) in its first free slot.

    Returns the slot index, -1 when both buckets are full, -2 when the order is already open.
    """
    first, second = open_buckets(tab.shape[1], src, intent_id)
    free = -1
    for base in (first, second):
        for i in range(base, base + BUCKET):
            stored = tab[T_ID, i]
            if stored == 0:
                if free < 0:
                    free = i
            elif stored == intent_id and tab[T_SRC, i] == src:
                return -2
    if free < 0:
        return -1
    tab[T_ID, free] = intent_id
    tab[T_SRC, free] = src
    tab[T_NOTIONAL, free] = notional
    return free


@njit(cache=True, nogil=True)
def open_clear(tab, slot):
    tab[T_ID, slot] = 0
    tab[T_SRC, slot] = 0
    tab[T_NOTIONAL, slot] = 0


@njit(cache=True, nogil=True)
def admit_new(
    wm,
    tab,
    st,
    src,
    intent_id,
    halted,
    risk_approved,
    sym,
    side,
    price,
    qty,
    multiplier,
    limit,
    created_ns,
    cmds,
    cursors,
    globals_,
):
    """Admit one NEW order and publish its command, or refuse it without changing anything.

    Returns ADMITTED or one REFUSED_* code. Checks run in this order: argument
    sanity (REFUSED_INVALID), HALT, the caller's risk decision, the source
    watermark (REFUSED_DUPLICATE), the notional limit, the open table
    (REFUSED_CAPACITY), the command ring (REFUSED_RING_FULL). Only an admitted
    order moves the watermark, adds its notional to st[ST_EXPOSURE] and enters the
    open table; a ring refusal undoes all three. The command carries sym, side,
    price, qty, intent_id as both intent and command id, created_ns, and src in
    CMD_AUX0 so the consumer can address the terminal release.
    """
    cap = tab.shape[1]
    ring = cmds.shape[0]
    if (
        tab.shape[0] != T_ROWS
        or cap < MIN_TABLE
        or cap & (cap - 1)
        or st.size < ST_WORDS
        or ring == 0
        or ring & (ring - 1)
        or src < 0
        or src >= wm.size
        or intent_id <= 0
        or intent_id > MAX_INTENT_ID
        or sym < 0
        or (side != SIDE_BUY and side != SIDE_SELL)
        or price <= 0
        or qty <= 0
        or multiplier <= 0
        or limit <= 0
        or price > INT64_MAX // multiplier
    ):
        return REFUSED_INVALID
    exposure = st[ST_EXPOSURE]
    if exposure < 0:
        return REFUSED_INVALID
    if halted:
        return REFUSED_HALT
    if not risk_approved:
        return REFUSED_RISK
    previous = wm[src]
    if intent_id <= previous:
        return REFUSED_DUPLICATE
    unit = price * multiplier
    if exposure > limit or qty > (limit - exposure) // unit:
        return REFUSED_LIMIT
    notional = unit * qty
    slot = open_insert(tab, src, intent_id, notional)
    if slot == -2:
        return REFUSED_DUPLICATE
    if slot < 0:
        return REFUSED_CAPACITY
    st[ST_EXPOSURE] = exposure + notional
    st[ST_OPEN] += 1
    wm[src] = intent_id
    if not write_cmd(
        cmds,
        cursors,
        ring - 1,
        globals_,
        OP_NEW,
        sym,
        side,
        price,
        qty,
        intent_id,
        intent_id,
        created_ns,
        0,
        0,
        price,
        0,
        0,
        src,
        0,
    ):
        open_clear(tab, slot)
        st[ST_EXPOSURE] = exposure
        st[ST_OPEN] -= 1
        wm[src] = previous
        return REFUSED_RING_FULL
    st[ST_ADMITTED] += 1
    return ADMITTED


@njit(cache=True, nogil=True)
def release_terminal(tab, st, src, intent_id):
    """Close the open order (src, intent_id) and give its notional back, exactly once.

    RELEASED on success. NOT_OPEN, with st[ST_STRAY] incremented and nothing
    changed, for an id that is not open: a repeated terminal, a terminal for an
    order that was never admitted, or a bad id. CORRUPT, nothing changed, when the
    books disagree (exposure below the order's notional or no open count).
    """
    cap = tab.shape[1]
    if tab.shape[0] != T_ROWS or cap < MIN_TABLE or cap & (cap - 1) or st.size < ST_WORDS:
        return CORRUPT
    if src < 0 or intent_id <= 0 or intent_id > MAX_INTENT_ID:
        st[ST_STRAY] += 1
        return NOT_OPEN
    slot = open_find(tab, src, intent_id)
    if slot < 0:
        st[ST_STRAY] += 1
        return NOT_OPEN
    notional = tab[T_NOTIONAL, slot]
    if st[ST_EXPOSURE] < notional or st[ST_OPEN] <= 0:
        return CORRUPT
    open_clear(tab, slot)
    st[ST_EXPOSURE] -= notional
    st[ST_OPEN] -= 1
    return RELEASED


def new_gate_state(
    n_sources: int, capacity: int, baseline_exposure: int = 0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Allocate (wm, tab, st): n_sources zero watermarks, an empty open table, and the books.

    capacity is the number of open-table slots: a power of two of at least 16.
    baseline_exposure seeds st[ST_EXPOSURE] with notional that is not in the table.
    Raises ValueError for any other value.
    """
    if not 1 <= n_sources <= MAX_SOURCES:
        raise ValueError(f"n_sources must be in 1..{MAX_SOURCES}, got {n_sources}")
    if capacity < MIN_TABLE or capacity & (capacity - 1):
        raise ValueError(f"capacity must be a power of two of at least {MIN_TABLE}, got {capacity}")
    if not 0 <= baseline_exposure <= INT64_MAX:
        raise ValueError(f"baseline_exposure must fit a non-negative int64, got {baseline_exposure}")
    wm = np.zeros(n_sources, dtype=np.int64)
    tab = np.zeros((T_ROWS, capacity), dtype=np.int64)
    st = np.zeros(ST_WORDS, dtype=np.int64)
    st[ST_EXPOSURE] = baseline_exposure
    return wm, tab, st
