"""Validation of the numeric subset of a packed market-data ring slot.

Not wired into live services. This does not validate symbol mappings, event
classes, schema versions, or fields absent from the packed representation.
"""

from numba import njit

from hft_platform.hotpath import layout as lyt


@njit(cache=True, nogil=True)
def valid_packed_event(row) -> bool:
    if len(row) != lyt.EVENT_WIDTH:
        return False
    kind = row[lyt.EV_KIND]
    if row[lyt.EV_SYM] < 0 or row[lyt.EV_EXCH_TS] < 0 or row[lyt.EV_LOCAL_TS] < 0:
        return False
    if kind == lyt.KIND_TICK:
        return row[lyt.EV_LAST_PX] > 0 and row[lyt.EV_LAST_QTY] >= 0
    if kind != lyt.KIND_BIDASK:
        return False
    nb = row[lyt.EV_N_BID]
    na = row[lyt.EV_N_ASK]
    if nb < 0 or nb > lyt.MAX_LEVELS or na < 0 or na > lyt.MAX_LEVELS:
        return False
    for i in range(nb):
        if row[lyt.EV_BID_PX + i] <= 0 or row[lyt.EV_BID_QTY + i] < 0:
            return False
    for i in range(na):
        if row[lyt.EV_ASK_PX + i] <= 0 or row[lyt.EV_ASK_QTY + i] < 0:
            return False
    return True
