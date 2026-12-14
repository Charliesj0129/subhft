"""Standalone one-way HALT signal for local experiments, not wired to trading.

The signal is intentionally monotonic; allocate a new control word for a new
session after an independently authorized rearm. It does not replace the
StormGuard lock, dispatch tickets, callbacks, or durable kill switch.
"""

from numba import njit

from hft_platform.hotpath._intrinsics import load_acquire, store_release


@njit(cache=True, nogil=True)
def raise_halt(control):
    store_release(control, 0, 1)


@njit(cache=True, nogil=True)
def is_halted(control):
    return load_acquire(control, 0) != 0


@njit(cache=True, nogil=True)
def raise_and_observe_halt(control):
    store_release(control, 0, 1)
    return load_acquire(control, 0) != 0
