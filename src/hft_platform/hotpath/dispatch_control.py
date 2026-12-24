"""Fail-closed seqlocked dispatch permit; written by one loop owner."""

from typing import Any

from numba import njit

from hft_platform.hotpath._intrinsics import fence_acquire, fence_release, load_acquire, store_release

INTRINSIC_RELEASE: Any = store_release
INTRINSIC_ACQUIRE: Any = load_acquire
INTRINSIC_FENCE_RELEASE: Any = fence_release
INTRINSIC_FENCE_ACQUIRE: Any = fence_acquire

DC_SEQ = 0
DC_ALLOWED = 1
DC_EPOCH = 2
DC_UNTIL = 3
DISPATCH_GATE_WORDS = {
    "order_mode": 4,
    "session": 5,
    "halt": 6,
    "dedup": 7,
    "capacity": 8,
    "symbol_rate": 9,
    "strategy_cb": 10,
    "global_cb": 11,
    "rate": 12,
    "degrade": 13,
    "shadow": 14,
    "client": 15,
    "backpressure": 16,
    "deadline": 17,
    "codec": 18,
    "ca": 19,
    "token": 20,
    "price_type": 21,
    "exchange": 22,
    "tracking": 23,
    "correlation": 24,
    "api_capacity": 25,
    "broker_capacity": 26,
    "admission": 27,
    "journal": 28,
    "target": 29,
}
DC_WIDTH = 32
DG_ALL = (1 << len(DISPATCH_GATE_WORDS)) - 1
DG_NEW = DG_ALL & ~(1 << (DISPATCH_GATE_WORDS["target"] - 4))
DG_CANCEL = sum(
    1 << (DISPATCH_GATE_WORDS[name] - 4)
    for name in (
        "shadow",
        "client",
        "correlation",
        "api_capacity",
        "broker_capacity",
        "target",
    )
)


@njit(cache=True, nogil=True)
def publish_dispatch_control(ctl: Any, allowed: int, epoch: int, until: int, gates: int = 0) -> None:
    if gates < 0 or gates > DG_ALL:
        gates = 0
    seq = ctl[DC_SEQ]
    INTRINSIC_RELEASE(ctl, DC_SEQ, seq + 1)
    INTRINSIC_FENCE_RELEASE()
    ctl[DC_ALLOWED] = allowed
    ctl[DC_EPOCH] = epoch
    ctl[DC_UNTIL] = until
    for word in range(4, 30):
        ctl[word] = (gates >> (word - 4)) & 1
    INTRINSIC_RELEASE(ctl, DC_SEQ, seq + 2)


@njit(cache=True, nogil=True)
def dispatch_control_allows(ctl: Any, epoch: int, now: int, required: int = DG_NEW) -> bool:
    if ctl.size < DC_WIDTH or required not in (DG_NEW, DG_CANCEL):
        return False
    seq = INTRINSIC_ACQUIRE(ctl, DC_SEQ)
    if seq & 1:
        return False
    allowed = ctl[DC_ALLOWED]
    current = ctl[DC_EPOCH]
    until = ctl[DC_UNTIL]
    gates_ok = True
    for word in range(4, 30):
        if required & (1 << (word - 4)) and ctl[word] != 1:
            gates_ok = False
    INTRINSIC_FENCE_ACQUIRE()
    return (
        gates_ok
        and INTRINSIC_ACQUIRE(ctl, DC_SEQ) == seq
        and allowed == 1
        and epoch > 0
        and current == epoch
        and now >= 0
        and now < until
    )
