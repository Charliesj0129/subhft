"""Kernel-owned pending-exposure ledger: an exact integer port of risk/pending_exposure.py.

The ledger is one preallocated int64 arena (new_ledger). Every function below is
njit(nogil) and takes the arena plus plain int64 arguments; no call allocates.
The arena owner is a single thread, exactly as PendingExposureLedger has a single
event-loop owner. Nothing here is wired into kernel.py or risk.py yet; P7 calls
these functions from the kernel.

Scope of the port (single account; strategy, symbol and side are dense indices):

  ledger_set_strategy_position  PendingExposureLedger.set_strategy_position
  ledger_set_position           set_position for the one account
  ledger_admit                  admit (with _admissible, _change, capacity reclaim)
  ledger_mark_sent              mark_sent
  ledger_ack                    ack without a broker alias
  ledger_terminal               terminal (has_cum=0 means cumulative=None)
  ledger_reject_unsent          reject_unsent
  ledger_observe_deal           observe_deal (deal ids are positive int64)
  ledger_begin_apply            begin_apply
  ledger_finish_apply           finish_apply
  ledger_fail_apply             fail_apply
  ledger_orphan                 orphan (freeze only; sym=-1 means symbol None)

Not ported (they stay on the Python ledger): broker aliases, amend_*, revalidate,
mark_unknown/resolve, orphan and fault resolution, recovery, replay and
checkpoint capture. Their absence only removes ways to clear a freeze, so the
kernel can only be more closed than the Python ledger, never more open.

Return codes. L_OK means the Python call returned a record (H_SEQ advanced);
L_NOOP means it returned None. Codes in [L_REJ_FIRST, L_ERR_FIRST) are
ExposureLimitError rejections without a record and change nothing. Codes in
[L_ERR_FIRST, L_FAULT_FIRST) are ExposureError without a record. Codes from
L_FAULT_FIRST are faults: the Python ledger journals an incident that freezes
the symbol (or everything, sym=-1 scopes and incident exhaustion) and raises with
a record; the kernel applies the same state change and returns the code.
CAPACITY_CODES are the faults Python raises as ExposureLimitError.
FAULT_TEXT and REJECT_TEXT hold the exact Python messages for each code.

Capacity never evicts a live order: only an order that is terminal with W == U
== 0, C == A and no unresolved orphan deal is reclaimed, lowest order id first,
under the same RECLAIM_BUDGET of 32 cleanup units. When nothing eligible is
left, admission faults with "order or bucket capacity", which freezes the
symbol: the NEW is refused and later admissions on that symbol stay closed.

Arena layout (all int64): a 64-word header (H_*), then buckets [NS, NY, 2,
BK_WIDTH], positions [NS, NY, P_WIDTH], symbol freeze counts [NY], the order pool
[cap_o, O_WIDTH], the order index (open addressing, home slot hash(order_id) & mask,
linear probing, backward-shift deletion), the deal pool [cap_d, D_WIDTH] and its
index, the orphan pool [cap_d, F_WIDTH] and its index, the eligible-order
min-heap [cap_o], and the free stacks of the order and deal pools. Order ids are
monotonic and never reused; the index is a table of pool slots, so live orders
are never displaced by a later id that shares a home slot.

Quantities are integer lots bounded by MAX_QTY = 2**63 - 1 (int64 max). Every
sum is checked before it is formed, so no intermediate wraps; this is what makes
the compiled and NUMBA_DISABLE_JIT runs bit-identical.
"""

from __future__ import annotations

import numpy as np
from numba import njit

MAX_QTY = 9_223_372_036_854_775_807
INT64_MIN = -9_223_372_036_854_775_808
RECLAIM_BUDGET = 32

H_SEQ = 0
H_NEXT_ID = 1
H_GLOBAL_FAULT = 2
H_GLOBAL_COUNT = 3
H_INCIDENTS = 4
H_DEAL_SLOTS = 5
H_N_ORDERS = 6
H_N_BUCKETS = 7
H_N_POS = 8
H_N_SPOS = 9
H_N_DEALS = 10
H_N_ORPHANS = 11
H_HEAP_N = 12
H_OFREE_N = 13
H_DFREE_N = 14
H_DUPLICATES = 15
H_LAST_ID = 16
H_CAP_ORDER = 20
H_CAP_BUCKET = 21
H_CAP_DEAL = 22
H_CAP_INCIDENT = 23
H_NS = 24
H_NY = 25
H_OMASK = 26
H_DMASK = 27
H_BUDGET = 28
H_O_BK = 32
H_O_POS = 33
H_O_SYMF = 34
H_O_OT = 35
H_O_OIX = 36
H_O_DT = 37
H_O_DIX = 38
H_O_FT = 39
H_O_FIX = 40
H_O_HEAP = 41
H_O_OFREE = 42
H_O_DFREE = 43
H_SIZE = 44
HEADER = 64

BK_W = 0
BK_U = 1
BK_OWNERS = 2
BK_WIDTH = 4

P_ACC = 0
P_ACC_INIT = 1
P_STR = 2
P_STR_INIT = 3
P_PENDING = 4
P_WIDTH = 8

O_ID = 0
O_ST = 1
O_SY = 2
O_SIDE = 3
O_Q = 4
O_W = 5
O_U = 6
O_A = 7
O_C = 8
O_D = 9
O_STATE = 10
O_NDEALS = 11
O_DHEAD = 12
O_ORPHANS = 13
O_ELIG = 14
O_WIDTH = 16

D_ID = 0
D_OID = 1
D_QTY = 2
D_STATE = 3
D_INCIDENT = 4
D_NEXT = 5
D_SY = 6
D_WIDTH = 8

F_ID = 0
F_INCIDENT = 1
F_HAS_ACCT = 2
F_SYM = 3
F_QTY = 4
F_WIDTH = 8

SIDE_BUY = 0
SIDE_SELL = 1

ST_RESERVED = 1
ST_SEND_UNCERTAIN = 2
ST_WORKING = 3
ST_TERMINAL_UNRESOLVED = 4
ST_TERMINAL = 5
STATE_TEXT = {
    ST_RESERVED: "reserved",
    ST_SEND_UNCERTAIN: "send_uncertain",
    ST_WORKING: "working",
    ST_TERMINAL_UNRESOLVED: "terminal_unresolved",
    ST_TERMINAL: "terminal",
}

DS_OBSERVED = 1
DS_BEGUN = 2
DS_APPLIED = 3
DEAL_STATE_TEXT = {DS_OBSERVED: "observed", DS_BEGUN: "begun", DS_APPLIED: "applied"}

L_OK = 0
L_NOOP = 1
L_REJ_FIRST = 10
L_REJ_QTY_ZERO = 10
L_REJ_FROZEN = 11
L_REJ_POS_UNINIT = 12
L_REJ_LIMIT = 13
L_ERR_FIRST = 20
L_ERR_APPLY_UNRESOLVED = 20
L_ERR_STALE_INCIDENT = 21
L_ERR_UNKNOWN_OUTCOME = 22
L_FAULT_FIRST = 32
F_INVALID_INT = 32
F_INVALID_IDENTITY = 33
F_CONFLICT_IDENTITY = 34
F_INVALID_SCOPE = 35
F_ID_EXHAUSTED = 36
F_UNKNOWN_ORDER = 37
F_AGG_OVERFLOW = 38
F_ADMIT_OVERFLOW = 39
F_ORDER_CAPACITY = 40
F_RECLAIM_BUDGET = 41
F_DEAL_CAPACITY = 42
F_INCIDENT_CAPACITY = 43
F_POSITION_CAPACITY = 44
F_DUP_STRATEGY_POS = 45
F_DUP_ACCOUNT_POS = 46
F_MISSING_STRATEGY_POS = 47
F_CONTRADICTORY_TERMINAL = 48
F_UNSENT_NOT_PROVEN = 49
F_INVALID_SEND = 50
F_INVALID_DEAL = 51
F_CONFLICT_DEAL = 52
F_ORPHAN_MISMATCH = 53
F_DEAL_EXCEEDS = 54
F_CONTRADICTORY_CUM = 55
F_UNKNOWN_DEAL = 56
F_APPLIED_EXCEEDS = 57
F_ACK_AFTER_TERMINAL = 58
F_INVALID_ORPHAN = 59
F_CONFLICT_ORPHAN = 60

REJECT_TEXT = {
    L_REJ_QTY_ZERO: "quantity must be positive",
    L_REJ_FROZEN: "scope frozen",
    L_REJ_POS_UNINIT: "position not initialized",
    L_REJ_LIMIT: "position limit",
    L_ERR_APPLY_UNRESOLVED: "deal application already unresolved",
    L_ERR_STALE_INCIDENT: "stale or unknown application incident",
    L_ERR_UNKNOWN_OUTCOME: "unknown outcome needs explicit resolution",
}
FAULT_TEXT = {
    F_INVALID_INT: "invalid or overflowing integer",
    F_INVALID_IDENTITY: "invalid order identity",
    F_CONFLICT_IDENTITY: "conflicting order identity",
    F_INVALID_SCOPE: "invalid order scope",
    F_ID_EXHAUSTED: "order id exhausted",
    F_UNKNOWN_ORDER: "unknown order",
    F_AGG_OVERFLOW: "aggregate overflow or underflow",
    F_ADMIT_OVERFLOW: "admission arithmetic overflow",
    F_ORDER_CAPACITY: "order or bucket capacity",
    F_RECLAIM_BUDGET: "reclaim budget exhausted",
    F_DEAL_CAPACITY: "deal capacity",
    F_INCIDENT_CAPACITY: "incident capacity",
    F_POSITION_CAPACITY: "position capacity",
    F_DUP_STRATEGY_POS: "invalid or duplicate strategy position",
    F_DUP_ACCOUNT_POS: "invalid or duplicate account position",
    F_MISSING_STRATEGY_POS: "missing strategy position",
    F_CONTRADICTORY_TERMINAL: "contradictory terminal",
    F_UNSENT_NOT_PROVEN: "unsent rejection not proven",
    F_INVALID_SEND: "invalid send transition",
    F_INVALID_DEAL: "invalid deal identity or quantity",
    F_CONFLICT_DEAL: "conflicting deal identity",
    F_ORPHAN_MISMATCH: "orphan attribution mismatch",
    F_DEAL_EXCEEDS: "deal exceeds order or terminal cumulative",
    F_CONTRADICTORY_CUM: "contradictory cumulative fill",
    F_UNKNOWN_DEAL: "unknown deal",
    F_APPLIED_EXCEEDS: "applied deal exceeds unbooked",
    F_ACK_AFTER_TERMINAL: "ack after terminal",
    F_INVALID_ORPHAN: "invalid orphan",
    F_CONFLICT_ORPHAN: "conflicting orphan identity",
}
CAPACITY_CODES = frozenset(
    (
        F_ID_EXHAUSTED,
        F_ORDER_CAPACITY,
        F_RECLAIM_BUDGET,
        F_DEAL_CAPACITY,
        F_INCIDENT_CAPACITY,
        F_POSITION_CAPACITY,
    )
)


def _table_size(capacity: int) -> int:
    size = 1
    while size < 2 * capacity:
        size <<= 1
    return size


def new_ledger(
    n_strategies: int,
    n_symbols: int,
    order_capacity: int = 10000,
    bucket_capacity: int = 10000,
    deal_capacity: int = 10000,
    incident_capacity: int = 10000,
) -> np.ndarray:
    """Allocate one arena; the only allocation the ledger ever makes.

    Capacities mean exactly what they mean for PendingExposureLedger (order,
    bucket, deal, incident; positions share bucket_capacity). The order pool has
    order_capacity rows and the deal and orphan pools deal_capacity rows, which
    is the most the Python ledger can hold under the same capacities.
    """
    dims = (n_strategies, n_symbols, order_capacity, bucket_capacity, deal_capacity, incident_capacity)
    if any(type(n) is not int or n < 1 for n in dims):
        raise ValueError("dimensions and capacities must be positive integers")
    to = _table_size(order_capacity)
    td = _table_size(deal_capacity)
    sizes = (
        ("bk", n_strategies * n_symbols * 2 * BK_WIDTH),
        ("pos", n_strategies * n_symbols * P_WIDTH),
        ("symf", n_symbols),
        ("ot", order_capacity * O_WIDTH),
        ("oix", to),
        ("dt", deal_capacity * D_WIDTH),
        ("dix", td),
        ("ft", deal_capacity * F_WIDTH),
        ("fix", td),
        ("heap", order_capacity),
        ("ofree", order_capacity),
        ("dfree", deal_capacity),
    )
    offsets = {}
    cursor = HEADER
    for name, size in sizes:
        offsets[name] = cursor
        cursor += size
    lg = np.zeros(cursor, dtype=np.int64)
    lg[H_NEXT_ID] = 1
    lg[H_CAP_ORDER] = order_capacity
    lg[H_CAP_BUCKET] = bucket_capacity
    lg[H_CAP_DEAL] = deal_capacity
    lg[H_CAP_INCIDENT] = incident_capacity
    lg[H_NS] = n_strategies
    lg[H_NY] = n_symbols
    lg[H_OMASK] = to - 1
    lg[H_DMASK] = td - 1
    lg[H_BUDGET] = RECLAIM_BUDGET
    for header, name in (
        (H_O_BK, "bk"),
        (H_O_POS, "pos"),
        (H_O_SYMF, "symf"),
        (H_O_OT, "ot"),
        (H_O_OIX, "oix"),
        (H_O_DT, "dt"),
        (H_O_DIX, "dix"),
        (H_O_FT, "ft"),
        (H_O_FIX, "fix"),
        (H_O_HEAP, "heap"),
        (H_O_OFREE, "ofree"),
        (H_O_DFREE, "dfree"),
    ):
        lg[header] = offsets[name]
    lg[H_SIZE] = cursor
    lg[offsets["ofree"] : offsets["ofree"] + order_capacity] = np.arange(order_capacity - 1, -1, -1)
    lg[offsets["dfree"] : offsets["dfree"] + deal_capacity] = np.arange(deal_capacity - 1, -1, -1)
    lg[H_OFREE_N] = order_capacity
    lg[H_DFREE_N] = deal_capacity
    return lg


@njit(cache=True, nogil=True)
def _fault(lg, sym, code):
    """Python _fault: an incident on (None, sym), or the global fault at incident capacity."""
    if lg[H_INCIDENTS] >= lg[H_CAP_INCIDENT]:
        lg[H_GLOBAL_FAULT] = 1
    else:
        lg[H_INCIDENTS] += 1
        if sym < 0:
            lg[H_GLOBAL_COUNT] += 1
        else:
            lg[lg[H_O_SYMF] + sym] += 1
    lg[H_SEQ] += 1
    return code


@njit(cache=True, nogil=True)
def _record(lg):
    lg[H_SEQ] += 1
    return L_OK


@njit(cache=True, nogil=True)
def ledger_frozen(lg, sym):
    """Python frozen(account, symbol) for the one account (recovery state not ported)."""
    return lg[H_GLOBAL_FAULT] != 0 or lg[H_GLOBAL_COUNT] != 0 or lg[lg[H_O_SYMF] + sym] != 0


@njit(cache=True, nogil=True)
def _bk(lg, st, sy, side):
    return lg[H_O_BK] + ((st * lg[H_NY] + sy) * 2 + side) * BK_WIDTH


@njit(cache=True, nogil=True)
def _pos(lg, st, sy):
    return lg[H_O_POS] + (st * lg[H_NY] + sy) * P_WIDTH


@njit(cache=True, nogil=True)
def _home(key, mask):
    """Multiplicative hash of a positive int64 key, formed without int64 overflow.

    Sequential order ids under a plain id & mask fill one contiguous run, and
    backward-shift deletion then scans the whole run (about the capacity) on
    every eviction. Spreading the ids keeps runs short at load factor <= 0.5.
    The product of a 31-bit value and a 32-bit constant stays below 2**63, so
    the compiled and interpreted kernels place every key in the same slot.
    """
    return ((((key & 0x7FFFFFFF) * 0x9E3779B1) >> 16) ^ (key >> 31)) & mask


@njit(cache=True, nogil=True)
def _find(lg, ix, mask, pool, width, key):
    """Pool row of key, or -1. Index words hold row + 1; 0 is empty."""
    if key <= 0:
        return -1
    i = _home(key, mask)
    while True:
        entry = lg[ix + i]
        if entry == 0:
            return -1
        row = entry - 1
        if lg[pool + row * width] == key:
            return row
        i = (i + 1) & mask


@njit(cache=True, nogil=True)
def _insert(lg, ix, mask, key, row):
    i = _home(key, mask)
    while lg[ix + i] != 0:
        i = (i + 1) & mask
    lg[ix + i] = row + 1


@njit(cache=True, nogil=True)
def _remove(lg, ix, mask, pool, width, key):
    """Backward-shift deletion keeps every probe chain unbroken without tombstones."""
    i = _home(key, mask)
    while lg[pool + (lg[ix + i] - 1) * width] != key:
        i = (i + 1) & mask
    j = i
    while True:
        j = (j + 1) & mask
        entry = lg[ix + j]
        if entry == 0:
            break
        k = _home(lg[pool + (entry - 1) * width], mask)
        if (j > i and (k <= i or k > j)) or (j < i and k <= i and k > j):
            lg[ix + i] = entry
            i = j
    lg[ix + i] = 0


@njit(cache=True, nogil=True)
def _olookup(lg, oid):
    return _find(lg, lg[H_O_OIX], lg[H_OMASK], lg[H_O_OT], O_WIDTH, oid)


@njit(cache=True, nogil=True)
def _dlookup(lg, deal_id):
    return _find(lg, lg[H_O_DIX], lg[H_DMASK], lg[H_O_DT], D_WIDTH, deal_id)


@njit(cache=True, nogil=True)
def _flookup(lg, deal_id):
    return _find(lg, lg[H_O_FIX], lg[H_DMASK], lg[H_O_FT], F_WIDTH, deal_id)


@njit(cache=True, nogil=True)
def ledger_order_row(lg, oid):
    """Arena offset of a live order's row (fields O_*), or -1 when not live."""
    p = _olookup(lg, oid)
    if p < 0:
        return -1
    return lg[H_O_OT] + p * O_WIDTH


@njit(cache=True, nogil=True)
def ledger_deal_row(lg, deal_id):
    """Arena offset of a recorded deal's row (fields D_*), or -1."""
    p = _dlookup(lg, deal_id)
    if p < 0:
        return -1
    return lg[H_O_DT] + p * D_WIDTH


@njit(cache=True, nogil=True)
def _heap_push(lg, oid):
    heap = lg[H_O_HEAP]
    i = lg[H_HEAP_N]
    lg[H_HEAP_N] = i + 1
    while i > 0:
        parent = (i - 1) >> 1
        if lg[heap + parent] <= oid:
            break
        lg[heap + i] = lg[heap + parent]
        i = parent
    lg[heap + i] = oid


@njit(cache=True, nogil=True)
def _heap_pop(lg):
    heap = lg[H_O_HEAP]
    n = lg[H_HEAP_N] - 1
    top = lg[heap]
    last = lg[heap + n]
    lg[H_HEAP_N] = n
    i = 0
    while True:
        child = 2 * i + 1
        if child >= n:
            break
        if child + 1 < n and lg[heap + child + 1] < lg[heap + child]:
            child += 1
        if lg[heap + child] >= last:
            break
        lg[heap + i] = lg[heap + child]
        i = child
    if n > 0:
        lg[heap + i] = last
    lg[heap + n] = 0
    return top


@njit(cache=True, nogil=True)
def ledger_first_eligible(lg):
    """Lowest reclaimable order id, or 0 (Python _EligibleOrders.first())."""
    if lg[H_HEAP_N] == 0:
        return 0
    return lg[lg[H_O_HEAP]]


@njit(cache=True, nogil=True)
def _eligible(lg, o):
    if (
        lg[o + O_STATE] == ST_TERMINAL
        and lg[o + O_W] == 0
        and lg[o + O_U] == 0
        and lg[o + O_C] == lg[o + O_A]
        and lg[o + O_ORPHANS] == 0
        and lg[o + O_ELIG] == 0
    ):
        lg[o + O_ELIG] = 1
        _heap_push(lg, lg[o + O_ID])


@njit(cache=True, nogil=True)
def _evict_one(lg):
    """Remove the lowest eligible order with its deals; zero-owner buckets disappear."""
    oid = _heap_pop(lg)
    p = _olookup(lg, oid)
    ot = lg[H_O_OT]
    o = ot + p * O_WIDTH
    dt = lg[H_O_DT]
    link = lg[o + O_DHEAD]
    while link != 0:
        row = link - 1
        d = dt + row * D_WIDTH
        link = lg[d + D_NEXT]
        _remove(lg, lg[H_O_DIX], lg[H_DMASK], dt, D_WIDTH, lg[d + D_ID])
        for k in range(D_WIDTH):
            lg[d + k] = 0
        lg[lg[H_O_DFREE] + lg[H_DFREE_N]] = row
        lg[H_DFREE_N] += 1
        lg[H_N_DEALS] -= 1
        lg[H_DEAL_SLOTS] -= 1
    b = _bk(lg, lg[o + O_ST], lg[o + O_SY], lg[o + O_SIDE])
    lg[b + BK_OWNERS] -= 1
    if lg[b + BK_OWNERS] == 0:
        lg[b + BK_W] = 0
        lg[b + BK_U] = 0
        lg[H_N_BUCKETS] -= 1
    _remove(lg, lg[H_O_OIX], lg[H_OMASK], ot, O_WIDTH, oid)
    for k in range(O_WIDTH):
        lg[o + k] = 0
    lg[lg[H_O_OFREE] + lg[H_OFREE_N]] = p
    lg[H_OFREE_N] += 1
    lg[H_N_ORDERS] -= 1


@njit(cache=True, nogil=True)
def _reclaim_or_fault(lg, sym, code, budget):
    """Remaining budget after one eviction, or minus a fault code."""
    if lg[H_HEAP_N] == 0:
        return -_fault(lg, sym, code)
    o = lg[H_O_OT] + _olookup(lg, lg[lg[H_O_HEAP]]) * O_WIDTH
    cost = 1 + lg[o + O_NDEALS]
    if cost > budget:
        return -_fault(lg, sym, F_RECLAIM_BUDGET)
    _evict_one(lg)
    return budget - cost


@njit(cache=True, nogil=True)
def _fits(v, d):
    """0 <= v + d <= MAX_QTY for v in [0, MAX_QTY], decided without forming the sum."""
    if d >= 0:
        return d <= MAX_QTY - v
    return v >= -d


@njit(cache=True, nogil=True)
def _change(lg, b_sym, b, dw, du):
    """Python _change on the bucket (identical to the strategy total for one account)."""
    if not (_fits(lg[b + BK_W], dw) and _fits(lg[b + BK_U], du)):
        return _fault(lg, b_sym, F_AGG_OVERFLOW)
    lg[b + BK_W] += dw
    lg[b + BK_U] += du
    return L_OK


@njit(cache=True, nogil=True)
def _admissible(lg, st, sy, side, qty, account_limit, strategy_limit, reduce_only):
    if qty < 0 or account_limit < 0 or strategy_limit < 0:
        return _fault(lg, sy, F_INVALID_INT)
    if qty == 0:
        return L_REJ_QTY_ZERO
    if ledger_frozen(lg, sy):
        return L_REJ_FROZEN
    pp = _pos(lg, st, sy)
    if lg[pp + P_ACC_INIT] == 0 or lg[pp + P_STR_INIT] == 0:
        return L_REJ_POS_UNINIT
    bb = _bk(lg, st, sy, SIDE_BUY)
    bs = _bk(lg, st, sy, SIDE_SELL)
    d = lg[bb + BK_U] - lg[bs + BK_U]
    working = lg[bb + BK_W] if side == SIDE_BUY else lg[bs + BK_W]
    pending = lg[pp + P_PENDING] != 0
    for k in range(2):
        if k == 0:
            position = lg[pp + P_ACC]
            limit = account_limit
        else:
            position = lg[pp + P_STR]
            limit = strategy_limit
        if (d > 0 and position > MAX_QTY - d) or (d < 0 and position < -MAX_QTY - d):
            return _fault(lg, sy, F_ADMIT_OVERFLOW)
        if qty > MAX_QTY - working:
            return _fault(lg, sy, F_ADMIT_OVERFLOW)
        effective = position + d
        wq = working + qty
        reducing = (effective > 0 and side == SIDE_SELL and wq <= effective) or (
            effective < 0 and side == SIDE_BUY and wq <= -effective
        )
        if pending:
            reducing = False
        if side == SIDE_BUY:
            if effective > 0 and wq > MAX_QTY - effective:
                return _fault(lg, sy, F_ADMIT_OVERFLOW)
            exposure = effective + wq
        else:
            if effective < 0 and wq > MAX_QTY + effective:
                return _fault(lg, sy, F_ADMIT_OVERFLOW)
            exposure = effective - wq
        if (reduce_only != 0 and not reducing) or (abs(exposure) > limit and not reducing):
            return L_REJ_LIMIT
    return L_OK


@njit(cache=True, nogil=True)
def ledger_admit(lg, st, sy, side, qty, account_limit, strategy_limit, reduce_only):
    """Reserve qty on (strategy, symbol, side). On L_OK the issued id is lg[H_LAST_ID].

    Order of checks, rejections and faults matches PendingExposureLedger.admit.
    reduce_only is 0 or 1. Ids run 1 .. MAX_QTY - 1: the kernel declares id
    exhaustion one id before Python because next_order_id must stay an int64.
    """
    if st < 0 or st >= lg[H_NS] or sy < 0 or sy >= lg[H_NY] or (side != SIDE_BUY and side != SIDE_SELL):
        return _fault(lg, -1, F_INVALID_SCOPE)
    if lg[H_NEXT_ID] == MAX_QTY:
        return _fault(lg, -1, F_ID_EXHAUSTED)
    r = _admissible(lg, st, sy, side, qty, account_limit, strategy_limit, reduce_only)
    if r != L_OK:
        return r
    b = _bk(lg, st, sy, side)
    budget = lg[H_BUDGET]
    while lg[H_N_ORDERS] >= lg[H_CAP_ORDER] or (lg[b + BK_OWNERS] == 0 and lg[H_N_BUCKETS] >= lg[H_CAP_BUCKET]):
        budget = _reclaim_or_fault(lg, sy, F_ORDER_CAPACITY, budget)
        if budget < 0:
            return -budget
    r = _change(lg, sy, b, qty, 0)
    if r != L_OK:
        return r
    if lg[b + BK_OWNERS] == 0:
        lg[H_N_BUCKETS] += 1
    lg[b + BK_OWNERS] += 1
    lg[H_OFREE_N] -= 1
    p = lg[lg[H_O_OFREE] + lg[H_OFREE_N]]
    oid = lg[H_NEXT_ID]
    o = lg[H_O_OT] + p * O_WIDTH
    lg[o + O_ID] = oid
    lg[o + O_ST] = st
    lg[o + O_SY] = sy
    lg[o + O_SIDE] = side
    lg[o + O_Q] = qty
    lg[o + O_W] = qty
    lg[o + O_STATE] = ST_RESERVED
    _insert(lg, lg[H_O_OIX], lg[H_OMASK], oid, p)
    lg[H_N_ORDERS] += 1
    lg[H_NEXT_ID] = oid + 1
    lg[H_LAST_ID] = oid
    return _record(lg)


@njit(cache=True, nogil=True)
def _key(lg, st, sy, side, oid):
    """Python _key: the order's row offset, -1 when not live, or minus a fault code."""
    if st < 0 or st >= lg[H_NS] or sy < 0 or sy >= lg[H_NY] or (side != SIDE_BUY and side != SIDE_SELL) or oid <= 0:
        return -_fault(lg, -1, F_INVALID_IDENTITY)
    p = _olookup(lg, oid)
    if p < 0:
        return -1
    o = lg[H_O_OT] + p * O_WIDTH
    if lg[o + O_ST] != st or lg[o + O_SY] != sy or lg[o + O_SIDE] != side:
        return -_fault(lg, -1, F_CONFLICT_IDENTITY)
    return o


@njit(cache=True, nogil=True)
def _reclaimed(lg, oid):
    if oid < lg[H_NEXT_ID]:
        lg[H_DUPLICATES] += 1
        return True
    return False


@njit(cache=True, nogil=True)
def _reported(lg, st, sy, side, oid):
    """Prologue of ack, terminal and observe_deal: row offset, or minus L_NOOP or a fault."""
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return o
    if o == -1:
        if _reclaimed(lg, oid):
            return -L_NOOP
        return -_fault(lg, sy, F_UNKNOWN_ORDER)
    return o


@njit(cache=True, nogil=True)
def ledger_mark_sent(lg, st, sy, side, oid):
    """reserved -> send_uncertain; persist before dispatch (L_NOOP if already sent)."""
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return -o
    if o == -1:
        return _fault(lg, sy, F_UNKNOWN_ORDER)
    if lg[o + O_STATE] == ST_SEND_UNCERTAIN:
        return L_NOOP
    if lg[o + O_STATE] != ST_RESERVED:
        return _fault(lg, sy, F_INVALID_SEND)
    lg[o + O_STATE] = ST_SEND_UNCERTAIN
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_reject_unsent(lg, st, sy, side, oid):
    """Release a reservation proven never sent."""
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return -o
    if o == -1:
        return _fault(lg, sy, F_UNKNOWN_ORDER)
    if lg[o + O_STATE] == ST_TERMINAL and lg[o + O_C] == 0:
        return L_NOOP
    if lg[o + O_STATE] != ST_RESERVED or lg[o + O_C] != 0 or lg[o + O_D] != 0:
        return _fault(lg, sy, F_UNSENT_NOT_PROVEN)
    r = _change(lg, sy, _bk(lg, st, sy, side), -lg[o + O_W], 0)
    if r != L_OK:
        return r
    lg[o + O_W] = 0
    lg[o + O_STATE] = ST_TERMINAL
    _eligible(lg, o)
    return _record(lg)


@njit(cache=True, nogil=True)
def _cumulative(lg, o, cumulative):
    sy = lg[o + O_SY]
    if cumulative < 0:
        return _fault(lg, sy, F_INVALID_INT)
    c = lg[o + O_C]
    if cumulative < c or cumulative > lg[o + O_Q] or cumulative - c > lg[o + O_W]:
        return _fault(lg, sy, F_CONTRADICTORY_CUM)
    delta = cumulative - c
    r = _change(lg, sy, _bk(lg, lg[o + O_ST], sy, lg[o + O_SIDE]), -delta, delta)
    if r != L_OK:
        return r
    lg[o + O_C] = cumulative
    lg[o + O_W] -= delta
    lg[o + O_U] += delta
    return L_OK


@njit(cache=True, nogil=True)
def ledger_ack(lg, st, sy, side, oid, has_cum, cumulative):
    """Broker acknowledgement without alias; has_cum=0 means cumulative=None."""
    o = _reported(lg, st, sy, side, oid)
    if o < 0:
        return -o
    state = lg[o + O_STATE]
    if state == ST_TERMINAL or state == ST_TERMINAL_UNRESOLVED:
        return _fault(lg, sy, F_ACK_AFTER_TERMINAL)
    previous_c = lg[o + O_C]
    if has_cum != 0:
        r = _cumulative(lg, o, cumulative)
        if r != L_OK:
            return r
    if state == ST_WORKING and lg[o + O_C] == previous_c:
        return L_NOOP
    lg[o + O_STATE] = ST_WORKING
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_terminal(lg, st, sy, side, oid, has_cum, cumulative):
    """Terminal report; has_cum=0 is terminal_unresolved, else releases remaining W."""
    o = _reported(lg, st, sy, side, oid)
    if o < 0:
        return -o
    if has_cum != 0 and cumulative < 0:
        return _fault(lg, sy, F_INVALID_INT)
    state = lg[o + O_STATE]
    if state == ST_TERMINAL:
        if has_cum == 0 or cumulative == lg[o + O_C]:
            return L_NOOP
        return _fault(lg, sy, F_CONTRADICTORY_TERMINAL)
    if has_cum == 0:
        if state == ST_TERMINAL_UNRESOLVED:
            return L_NOOP
        lg[o + O_STATE] = ST_TERMINAL_UNRESOLVED
    else:
        r = _cumulative(lg, o, cumulative)
        if r != L_OK:
            return r
        r = _change(lg, sy, _bk(lg, st, sy, side), -lg[o + O_W], 0)
        if r != L_OK:
            return r
        lg[o + O_W] = 0
        lg[o + O_STATE] = ST_TERMINAL
        _eligible(lg, o)
    return _record(lg)


@njit(cache=True, nogil=True)
def _orphan_mismatch(lg, fp, sy, qty):
    f = lg[H_O_FT] + fp * F_WIDTH
    return lg[f + F_QTY] != qty or (lg[f + F_SYM] >= 0 and lg[f + F_SYM] != sy)


@njit(cache=True, nogil=True)
def _add_deal(lg, o, deal_id, qty):
    lg[H_DFREE_N] -= 1
    row = lg[lg[H_O_DFREE] + lg[H_DFREE_N]]
    d = lg[H_O_DT] + row * D_WIDTH
    lg[d + D_ID] = deal_id
    lg[d + D_OID] = lg[o + O_ID]
    lg[d + D_QTY] = qty
    lg[d + D_STATE] = DS_OBSERVED
    lg[d + D_SY] = lg[o + O_SY]
    lg[d + D_NEXT] = lg[o + O_DHEAD]
    lg[o + O_DHEAD] = row + 1
    lg[o + O_NDEALS] += 1
    _insert(lg, lg[H_O_DIX], lg[H_DMASK], deal_id, row)
    lg[H_N_DEALS] += 1


@njit(cache=True, nogil=True)
def ledger_observe_deal(lg, st, sy, side, oid, deal_id, qty):
    """Record a broker deal (W -> U); a known identical deal is L_NOOP."""
    o = _reported(lg, st, sy, side, oid)
    if o < 0:
        return -o
    if qty < 0:
        return _fault(lg, sy, F_INVALID_INT)
    if deal_id <= 0 or qty == 0:
        return _fault(lg, sy, F_INVALID_DEAL)
    dp = _dlookup(lg, deal_id)
    if dp >= 0:
        d = lg[H_O_DT] + dp * D_WIDTH
        if lg[d + D_OID] != oid or lg[d + D_QTY] != qty:
            return _fault(lg, -1, F_CONFLICT_DEAL)
        return L_NOOP
    fp = _flookup(lg, deal_id)
    if fp >= 0 and _orphan_mismatch(lg, fp, sy, qty):
        return _fault(lg, -1, F_ORPHAN_MISMATCH)
    if qty > lg[o + O_Q] - lg[o + O_D]:
        return _fault(lg, sy, F_DEAL_EXCEEDS)
    new_d = lg[o + O_D] + qty
    if lg[o + O_STATE] == ST_TERMINAL and new_d > lg[o + O_C]:
        return _fault(lg, sy, F_DEAL_EXCEEDS)
    budget = lg[H_BUDGET]
    while fp < 0 and lg[H_DEAL_SLOTS] >= lg[H_CAP_DEAL]:
        budget = _reclaim_or_fault(lg, sy, F_DEAL_CAPACITY, budget)
        if budget < 0:
            return -budget
    new_c = lg[o + O_C]
    if new_d > new_c:
        new_c = new_d
    r = _cumulative(lg, o, new_c)
    if r != L_OK:
        return r
    lg[o + O_D] = new_d
    _add_deal(lg, o, deal_id, qty)
    if fp < 0:
        lg[H_DEAL_SLOTS] += 1
    else:
        lg[o + O_ORPHANS] += 1
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_begin_apply(lg, st, sy, side, oid, deal_id):
    """Open an apply incident (freezes the symbol) before touching the position store.

    On L_OK the incident id is lg[H_SEQ] (Python: seq + 1 before the record).
    """
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return -o
    if o == -1 and _reclaimed(lg, oid):
        return L_NOOP
    dp = _dlookup(lg, deal_id)
    if dp < 0:
        return _fault(lg, sy, F_UNKNOWN_DEAL)
    d = lg[H_O_DT] + dp * D_WIDTH
    if lg[d + D_OID] != oid:
        return _fault(lg, sy, F_UNKNOWN_DEAL)
    if lg[d + D_STATE] == DS_APPLIED:
        return L_NOOP
    if lg[d + D_STATE] != DS_OBSERVED:
        return L_ERR_APPLY_UNRESOLVED
    if lg[H_INCIDENTS] >= lg[H_CAP_INCIDENT]:
        return _fault(lg, sy, F_INCIDENT_CAPACITY)
    lg[H_INCIDENTS] += 1
    lg[lg[H_O_SYMF] + sy] += 1
    lg[_pos(lg, st, sy) + P_PENDING] += 1
    lg[d + D_INCIDENT] = lg[H_SEQ] + 1
    lg[d + D_STATE] = DS_BEGUN
    return _record(lg)


@njit(cache=True, nogil=True)
def _active_deal(lg, oid, deal_id, incident_id):
    dp = _dlookup(lg, deal_id)
    if dp < 0:
        return -1
    d = lg[H_O_DT] + dp * D_WIDTH
    if lg[d + D_OID] != oid or lg[d + D_INCIDENT] != incident_id or lg[d + D_STATE] != DS_BEGUN:
        return -1
    return d


@njit(cache=True, nogil=True)
def _end_apply(lg, st, sy):
    lg[H_INCIDENTS] -= 1
    lg[lg[H_O_SYMF] + sy] -= 1
    lg[_pos(lg, st, sy) + P_PENDING] -= 1


@njit(cache=True, nogil=True)
def ledger_finish_apply(lg, st, sy, side, oid, deal_id, incident_id):
    """Position store applied the deal: U -> position, close the incident."""
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return -o
    d = _active_deal(lg, oid, deal_id, incident_id)
    if d < 0:
        return L_ERR_STALE_INCIDENT
    qty = lg[d + D_QTY]
    if qty > lg[o + O_U]:
        return _fault(lg, sy, F_APPLIED_EXCEEDS)
    pp = _pos(lg, st, sy)
    for k in (P_ACC, P_STR):
        p = lg[pp + k]
        if side == SIDE_BUY:
            if p >= 0 and qty > MAX_QTY - p:
                return _fault(lg, sy, F_INVALID_INT)
        else:
            if p <= 0 and qty > MAX_QTY + p:
                return _fault(lg, sy, F_INVALID_INT)
    r = _change(lg, sy, _bk(lg, st, sy, side), 0, -qty)
    if r != L_OK:
        return r
    lg[o + O_U] -= qty
    lg[o + O_A] += qty
    if side == SIDE_BUY:
        lg[pp + P_ACC] += qty
        lg[pp + P_STR] += qty
    else:
        lg[pp + P_ACC] -= qty
        lg[pp + P_STR] -= qty
    lg[d + D_STATE] = DS_APPLIED
    _end_apply(lg, st, sy)
    _eligible(lg, o)
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_fail_apply(lg, st, sy, side, oid, deal_id, incident_id):
    """Position store proved the deal not applied: keep U, close the incident."""
    o = _key(lg, st, sy, side, oid)
    if o < -1:
        return -o
    d = _active_deal(lg, oid, deal_id, incident_id)
    if d < 0:
        return L_ERR_STALE_INCIDENT
    _end_apply(lg, st, sy)
    lg[d + D_STATE] = DS_OBSERVED
    lg[d + D_INCIDENT] = 0
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_orphan(lg, has_account, sym, deal_id, qty):
    """Unattributed deal: freeze sym (or everything when account or symbol is unknown).

    sym = -1 means symbol None. A symbol outside the kernel universe is refused
    with a global fault, which closes more than Python would, never less.
    """
    if qty < 0:
        return _fault(lg, -1, F_INVALID_INT)
    if deal_id <= 0 or qty == 0 or sym < -1 or sym >= lg[H_NY]:
        return _fault(lg, -1, F_INVALID_ORPHAN)
    fp = _flookup(lg, deal_id)
    if fp >= 0:
        f = lg[H_O_FT] + fp * F_WIDTH
        if lg[f + F_HAS_ACCT] != has_account or lg[f + F_SYM] != sym or lg[f + F_QTY] != qty:
            return _fault(lg, -1, F_CONFLICT_ORPHAN)
        return L_NOOP
    dp = _dlookup(lg, deal_id)
    if dp >= 0:
        d = lg[H_O_DT] + dp * D_WIDTH
        if lg[d + D_QTY] != qty or (sym >= 0 and sym != lg[d + D_SY]):
            return _fault(lg, -1, F_CONFLICT_ORPHAN)
        return L_NOOP
    budget = lg[H_BUDGET]
    while lg[H_DEAL_SLOTS] >= lg[H_CAP_DEAL]:
        budget = _reclaim_or_fault(lg, -1, F_DEAL_CAPACITY, budget)
        if budget < 0:
            return -budget
    if lg[H_INCIDENTS] >= lg[H_CAP_INCIDENT]:
        return _fault(lg, -1, F_INCIDENT_CAPACITY)
    lg[H_INCIDENTS] += 1
    if has_account != 0 and sym >= 0:
        lg[lg[H_O_SYMF] + sym] += 1
    else:
        lg[H_GLOBAL_COUNT] += 1
    row = lg[H_N_ORPHANS]
    f = lg[H_O_FT] + row * F_WIDTH
    lg[f + F_ID] = deal_id
    lg[f + F_INCIDENT] = lg[H_SEQ] + 1
    lg[f + F_HAS_ACCT] = has_account
    lg[f + F_SYM] = sym
    lg[f + F_QTY] = qty
    _insert(lg, lg[H_O_FIX], lg[H_DMASK], deal_id, row)
    lg[H_N_ORPHANS] = row + 1
    lg[H_DEAL_SLOTS] += 1
    return _record(lg)


@njit(cache=True, nogil=True)
def _scope_ok(lg, st, sy):
    return 0 <= st < lg[H_NS] and 0 <= sy < lg[H_NY]


@njit(cache=True, nogil=True)
def ledger_set_strategy_position(lg, st, sy, qty):
    """Initial strategy position from a complete trusted reconciliation (once)."""
    if not _scope_ok(lg, st, sy):
        return _fault(lg, -1, F_INVALID_SCOPE)
    if qty == INT64_MIN:
        return _fault(lg, sy, F_INVALID_INT)
    pp = _pos(lg, st, sy)
    if lg[pp + P_STR_INIT] != 0:
        return _fault(lg, sy, F_DUP_STRATEGY_POS)
    if lg[H_N_SPOS] >= lg[H_CAP_BUCKET]:
        return _fault(lg, sy, F_POSITION_CAPACITY)
    lg[pp + P_STR] = qty
    lg[pp + P_STR_INIT] = 1
    lg[H_N_SPOS] += 1
    return _record(lg)


@njit(cache=True, nogil=True)
def ledger_set_position(lg, st, sy, qty):
    """Initial account position for the one account (once, after the strategy position)."""
    if not _scope_ok(lg, st, sy):
        return _fault(lg, -1, F_INVALID_SCOPE)
    if qty == INT64_MIN:
        return _fault(lg, sy, F_INVALID_INT)
    pp = _pos(lg, st, sy)
    if lg[pp + P_ACC_INIT] != 0:
        return _fault(lg, sy, F_DUP_ACCOUNT_POS)
    if lg[pp + P_STR_INIT] == 0:
        return _fault(lg, sy, F_MISSING_STRATEGY_POS)
    if lg[H_N_POS] >= lg[H_CAP_BUCKET]:
        return _fault(lg, sy, F_POSITION_CAPACITY)
    lg[pp + P_ACC] = qty
    lg[pp + P_ACC_INIT] = 1
    lg[H_N_POS] += 1
    return _record(lg)


_CK_SEED = np.uint64(0x4C45444745523031)
_CK_GAMMA = np.uint64(0x9E3779B97F4A7C15)
_CK_MUL_A = np.uint64(0xBF58476D1CE4E5B9)
_CK_MUL_B = np.uint64(0x94D049BB133111EB)
_CK_S30 = np.uint64(30)
_CK_S27 = np.uint64(27)
_CK_S31 = np.uint64(31)
_CK_VERSION = 1


@njit(cache=True, nogil=True, inline="always")
def _ck_mix(state, word):
    x = (state ^ np.uint64(word)) + _CK_GAMMA
    x = (x ^ (x >> _CK_S30)) * _CK_MUL_A
    x = (x ^ (x >> _CK_S27)) * _CK_MUL_B
    return x ^ (x >> _CK_S31)


@njit(cache=True, nogil=True, inline="always")
def _ck_row(lg, st, sy):
    pp = _pos(lg, st, sy)
    b = _bk(lg, st, sy, SIDE_BUY)
    s = _bk(lg, st, sy, SIDE_SELL)
    return lg[pp + P_ACC], lg[b + BK_W], lg[b + BK_U], lg[s + BK_W], lg[s + BK_U]


@njit(cache=True, nogil=True)
def ledger_checksum(lg):
    """risk/ledger_checksum.state_checksum of the arena, version 1, without allocating.

    One canonical row per (strategy, symbol) with a non-zero account position or
    bucket value, in (strategy, symbol) order: the CHECKPOINT w3 value the
    ledger mirror recomputes from its replayed PendingExposureLedger.
    """
    ns = lg[H_NS]
    ny = lg[H_NY]
    rows = 0
    for st in range(ns):
        for sy in range(ny):
            pos, bw, bu, sw, su = _ck_row(lg, st, sy)
            if pos != 0 or bw != 0 or bu != 0 or sw != 0 or su != 0:
                rows += 1
    h = _ck_mix(_ck_mix(_CK_SEED, _CK_VERSION), rows)
    for st in range(ns):
        for sy in range(ny):
            pos, bw, bu, sw, su = _ck_row(lg, st, sy)
            if pos != 0 or bw != 0 or bu != 0 or sw != 0 or su != 0:
                h = _ck_mix(h, st)
                h = _ck_mix(h, sy)
                h = _ck_mix(h, pos)
                h = _ck_mix(h, bw)
                h = _ck_mix(h, bu)
                h = _ck_mix(h, sw)
                h = _ck_mix(h, su)
    return np.int64(h)


_ORDER_EXPORT = (O_ST, O_SY, O_SIDE, O_Q, O_W, O_U, O_A, O_C, O_D, O_STATE, O_NDEALS, O_ORPHANS)


def export_state(lg: np.ndarray) -> dict:
    """Plain-Python view of the arena for tests and diagnostics; allocates, never on the hot path."""
    ns, ny = int(lg[H_NS]), int(lg[H_NY])
    buckets = {}
    positions = {}
    strategy_positions = {}
    pending = {}
    for st in range(ns):
        for sy in range(ny):
            pp = int(_pos(lg, st, sy))
            if lg[pp + P_ACC_INIT]:
                positions[(st, sy)] = int(lg[pp + P_ACC])
            if lg[pp + P_STR_INIT]:
                strategy_positions[(st, sy)] = int(lg[pp + P_STR])
            if lg[pp + P_PENDING]:
                pending[(st, sy)] = int(lg[pp + P_PENDING])
            for side in (SIDE_BUY, SIDE_SELL):
                b = int(_bk(lg, st, sy, side))
                if lg[b + BK_OWNERS]:
                    buckets[(st, sy, side)] = (int(lg[b + BK_W]), int(lg[b + BK_U]))
    cap_o, cap_d = int(lg[H_CAP_ORDER]), int(lg[H_CAP_DEAL])
    ot = lg[int(lg[H_O_OT]) : int(lg[H_O_OT]) + cap_o * O_WIDTH].reshape(cap_o, O_WIDTH)
    live = ot[ot[:, O_ID] != 0]
    orders = {row[0]: tuple(row[1:]) for row in live[:, (O_ID, *_ORDER_EXPORT)].tolist()}
    dt = lg[int(lg[H_O_DT]) : int(lg[H_O_DT]) + cap_d * D_WIDTH].reshape(cap_d, D_WIDTH)
    used = dt[dt[:, D_ID] != 0]
    deals = {row[0]: tuple(row[1:]) for row in used[:, (D_ID, D_OID, D_QTY, D_STATE, D_INCIDENT)].tolist()}
    n_orphans = int(lg[H_N_ORPHANS])
    ft = lg[int(lg[H_O_FT]) : int(lg[H_O_FT]) + n_orphans * F_WIDTH].reshape(n_orphans, F_WIDTH)
    orphans = {row[0]: tuple(row[1:]) for row in ft[:, (F_ID, F_INCIDENT, F_HAS_ACCT, F_SYM, F_QTY)].tolist()}
    return {
        "seq": int(lg[H_SEQ]),
        "next_order_id": int(lg[H_NEXT_ID]),
        "duplicate_count": int(lg[H_DUPLICATES]),
        "global_fault": bool(lg[H_GLOBAL_FAULT]),
        "global_count": int(lg[H_GLOBAL_COUNT]),
        "incidents": int(lg[H_INCIDENTS]),
        "deal_slots": int(lg[H_DEAL_SLOTS]),
        "symbol_counts": tuple(int(lg[int(lg[H_O_SYMF]) + s]) for s in range(ny)),
        "first_eligible": int(ledger_first_eligible(lg)),
        "buckets": buckets,
        "positions": positions,
        "strategy_positions": strategy_positions,
        "pending_applies": pending,
        "orders": orders,
        "deals": deals,
        "orphans": orphans,
    }
